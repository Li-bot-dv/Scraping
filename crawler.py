import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())


def expand_urls(start_urls: list[str]) -> list[str]:
    expanded = []
    for raw in start_urls:
        url = raw.strip()
        match = re.search(r"\[(\d+)-(\d+)\]", url)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            for i in range(start, end + 1):
                expanded.append(re.sub(r"\[\d+-\d+\]", str(i), url))
        else:
            expanded.append(url)
    return expanded


def normalize_css(selector: str) -> str:
    return re.sub(r":contains\(", ":-soup-contains(", selector)


def extract_fields(html: str, selectors: list[dict], parent_id: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    data = {}
    for sel in selectors:
        if parent_id not in sel.get("parentSelectors", []):
            continue
        stype = sel.get("type")
        css = normalize_css(sel.get("selector", ""))
        field_id = sel["id"]

        if stype not in ("SelectorText", "SelectorElementAttribute") or not css or css == "no":
            continue

        try:
            if stype == "SelectorText":
                els = soup.select(css)
                sep = "\n" if "WithSeparator" in sel.get("multipleType", "") else " | "
                data[field_id] = sep.join(e.get_text(" ", strip=True) for e in els if e.get_text(strip=True))
            elif stype == "SelectorElementAttribute":
                el = soup.select_one(css)
                attr = sel.get("extractAttribute", "")
                data[field_id] = el.get(attr, "").strip() if el and el.get(attr) else ""
        except Exception:
            data[field_id] = ""
    return data


def ai_extract_job(page_text: str, provider: str, api_key: str) -> dict:
    prompt = f"""
Extract job posting fields from the Vietnamese/English text below and return ONLY valid JSON.
Keys required:
"Company", "Job Title", "Salary", "Location", "Post Date", "Function", "Seniority", "Skills", "Job Description", "Job Requirement", "Welfare"
If a field is not present, return "".

Text:
{page_text[:10000]}
"""
    try:
        if provider == "Gemini":
            from google import genai
            client = genai.Client(api_key=api_key)
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            return json.loads(resp.text)
        elif provider == "OpenAI":
            from openai import OpenAI
            client = OpenAI(api_key=api_key)
            resp = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_object"},
            )
            return json.loads(resp.choices[0].message.content)
    except Exception:
        return {}
    return {}


def ai_normalize_batch(rows: list[dict], provider: str, api_key: str) -> list[dict]:
    batch_size = 20
    for i in range(0, len(rows), batch_size):
        chunk = rows[i : i + batch_size]
        mini = [
            {
                "idx": j,
                "Salary": r.get("Salary", ""),
                "Location": r.get("Location", ""),
                "Seniority": r.get("Seniority", ""),
            }
            for j, r in enumerate(chunk)
        ]
        prompt = f"""
Standardize these job records and return JSON object {{"items": [...]}}.
For each item keep "idx", and add:
- "Salary_Clean": e.g., "15-20M VND", "Up to $2000", or "Negotiable"
- "City_Clean": main city/cities (e.g., "Ho Chi Minh", "Ha Noi", "Da Nang", "Remote")
- "Seniority_Clean": one of ["Intern", "Fresher", "Junior", "Middle", "Senior", "Lead/Manager", "Director+", "Mass/Entry", "Other"]

Input:
{json.dumps(mini, ensure_ascii=False)}
"""
        try:
            if provider == "Gemini":
                from google import genai
                client = genai.Client(api_key=api_key)
                resp = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=prompt,
                    config={"response_mime_type": "application/json"},
                )
                parsed = json.loads(resp.text)
            elif provider == "OpenAI":
                from openai import OpenAI
                client = OpenAI(api_key=api_key)
                resp = client.chat.completions.create(
                    model="gpt-4o-mini",
                    messages=[{"role": "user", "content": prompt}],
                    response_format={"type": "json_object"},
                )
                parsed = json.loads(resp.choices[0].message.content)
            else:
                continue

            for item in parsed.get("items", []):
                idx = item.get("idx")
                if idx is not None and 0 <= idx < len(chunk):
                    chunk[idx]["Salary_Clean"] = item.get("Salary_Clean", "")
                    chunk[idx]["City_Clean"] = item.get("City_Clean", "")
                    chunk[idx]["Seniority_Clean"] = item.get("Seniority_Clean", "")
        except Exception:
            continue
    return rows


async def paginate_and_collect_snapshots(page, selectors: list[dict], max_pages: int = 12) -> list[str]:
    snapshots = []

    if any(s.get("type") == "SelectorElementScroll" for s in selectors):
        prev_h = 0
        for _ in range(8):
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(1200)
            curr_h = await page.evaluate("document.body.scrollHeight")
            if curr_h == prev_h:
                break
            prev_h = curr_h

    snapshots.append(await page.content())

    click_sel = next((s for s in selectors if s.get("type") == "SelectorElementClick"), None)
    if not click_sel:
        return snapshots

    btn_css = click_sel["clickElementSelector"]
    delay = min(click_sel.get("delay", 1500), 2500)
    click_type = click_sel.get("clickType", "clickMore")
    clicked_texts = set()

    for _ in range(max_pages):
        try:
            loc = page.locator(btn_css)
            count = await loc.count()
            if count == 0:
                break

            target = None
            if click_type == "clickMore":
                cand = loc.last if count > 1 else loc.first
                if await cand.is_visible() and await cand.is_enabled():
                    target = cand
            else:
                for idx in range(count):
                    cand = loc.nth(idx)
                    if not await cand.is_visible():
                        continue
                    txt = (await cand.inner_text()).strip()
                    if txt in ("1", "«", "‹", "Previous", ""):
                        if txt == "":
                            target = cand
                            break
                        continue
                    if txt not in clicked_texts:
                        clicked_texts.add(txt)
                        target = cand
                        break

            if not target:
                break

            before_len = len(snapshots[-1])
            await target.scroll_into_view_if_needed()
            await target.click(timeout=5000)
            await page.wait_for_timeout(delay)
            after_html = await page.content()

            if after_html == snapshots[-1] or (click_type == "clickMore" and abs(len(after_html) - before_len) < 20):
                break
            snapshots.append(after_html)
        except Exception:
            break

    return snapshots


async def crawl_single_url(context, semaphore, url, entry, use_ai, provider, api_key, log_cb):
    sitemap = entry["config"]
    selectors = sitemap["selectors"]
    link_sel = next((s for s in selectors if s.get("type") == "SelectorLink"), None)
    wrapper_sel = next((s for s in selectors if s.get("id", "").lower() in ("wrapper", "record_wrapper")), None)
    click_sel = next((s for s in selectors if s.get("type") == "SelectorElementClick"), None)

    rows = []
    async with semaphore:
        page = await context.new_page()
        try:
            log_cb(f"Opening: {url}")
            await page.goto(url, timeout=35000, wait_until="domcontentloaded")
            await page.wait_for_timeout(1500)

            snapshots = await paginate_and_collect_snapshots(page, selectors)

            if link_sel:
                job_links = []
                seen_links = set()
                for html in snapshots:
                    soup = BeautifulSoup(html, "html.parser")
                    for a in soup.select(normalize_css(link_sel["selector"])):
                        href = a.get("href")
                        if href:
                            full = urljoin(page.url, href)
                            if full not in seen_links:
                                seen_links.add(full)
                                job_links.append(full)

                log_cb(f"Found {len(job_links)} job links on {url}")
                for j_url in job_links:
                    try:
                        await page.goto(j_url, timeout=30000, wait_until="domcontentloaded")
                        await page.wait_for_timeout(1000)
                        j_html = await page.content()
                        row = extract_fields(j_html, selectors, link_sel["id"])

                        missing_core = not row.get("Job Title") or not row.get("Job Description") or not row.get("Salary")
                        if use_ai and api_key and missing_core:
                            clean_text = BeautifulSoup(j_html, "html.parser").get_text("\n", strip=True)
                            ai_row = ai_extract_job(clean_text, provider, api_key)
                            for k, v in ai_row.items():
                                if not row.get(k) and v:
                                    row[k] = v

                        row["Sitemap"] = sitemap["_id"]
                        row["Category"] = entry["category"]
                        row["Source_URL"] = j_url
                        if row.get("Job Title") or row.get("Company"):
                            rows.append(row)
                    except Exception as e:
                        log_cb(f"Skipped detail {j_url}: {e}")

            elif wrapper_sel:
                seen_cards = set()
                for html in snapshots:
                    soup = BeautifulSoup(html, "html.parser")
                    root_fields = extract_fields(html, selectors, "_root")
                    if click_sel:
                        root_fields.update(extract_fields(html, selectors, click_sel["id"]))

                    for card in soup.select(normalize_css(wrapper_sel["selector"])):
                        row = extract_fields(str(card), selectors, wrapper_sel["id"])
                        for k, v in root_fields.items():
                            if not row.get(k) and v:
                                row[k] = v

                        sig = (row.get("Company", ""), row.get("Job Title", ""), row.get("Location", ""), row.get("Salary", ""))
                        if any(sig[:2]) and sig not in seen_cards:
                            seen_cards.add(sig)
                            row["Sitemap"] = sitemap["_id"]
                            row["Category"] = entry["category"]
                            row["Source_URL"] = url
                            rows.append(row)

        except Exception as e:
            log_cb(f"Error on {url}: {e}")
        finally:
            await page.close()
    return rows


async def _install_playwright_chromium(log_cb) -> None:
    """Download Playwright's Chromium binary if missing."""
    log_cb("Playwright Chromium not found. Downloading Chromium (first run only)...")
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "playwright", "install", "chromium"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"playwright install chromium failed (exit {result.returncode}): {details[-500:]}")


async def _launch_chromium(p, headless: bool, log_cb):
    """Launch Chromium with container-safe flags and automatic binary installation/fallback."""
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not headless:
        log_cb("No display detected on Linux; forcing headless mode.")
        headless = True

    launch_args = ["--disable-blink-features=AutomationControlled"]
    if sys.platform.startswith("linux"):
        launch_args.extend(
            [
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ]
        )

    launch_kwargs = {"headless": headless, "args": launch_args}

    installed_now = False
    install_err = None
    if not Path(p.chromium.executable_path).exists():
        try:
            await _install_playwright_chromium(log_cb)
            installed_now = True
        except Exception as exc:
            install_err = exc

    try:
        return await p.chromium.launch(**launch_kwargs)
    except Exception as launch_err:
        if "Executable doesn't exist" in str(launch_err) and not installed_now:
            try:
                await _install_playwright_chromium(log_cb)
                return await p.chromium.launch(**launch_kwargs)
            except Exception as exc:
                install_err = exc

        if sys.platform.startswith("linux"):
            sys_chromium = shutil.which("chromium") or shutil.which("chromium-browser")
            if sys_chromium:
                log_cb(f"Falling back to system Chromium at {sys_chromium}...")
                return await p.chromium.launch(**launch_kwargs, executable_path=sys_chromium)

        if install_err is not None:
            raise RuntimeError(f"{launch_err} (Chromium auto-install also failed: {install_err})") from launch_err
        raise


async def run_selected_sitemaps(
    selected_entries: list[dict],
    concurrency: int = 3,
    headless: bool = True,
    use_ai_fallback: bool = False,
    use_ai_normalize: bool = False,
    provider: str = "Gemini",
    api_key: str = "",
    log_cb=print,
) -> list[dict]:
    all_rows = []
    semaphore = asyncio.Semaphore(concurrency)

    async with async_playwright() as p:
        browser = await _launch_chromium(p, headless, log_cb)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            viewport={"width": 1366, "height": 768},
        )

        tasks = []
        for entry in selected_entries:
            urls = expand_urls(entry["config"]["startUrl"])
            for u in urls:
                tasks.append(
                    crawl_single_url(context, semaphore, u, entry, use_ai_fallback, provider, api_key, log_cb)
                )

        results = await asyncio.gather(*tasks)
        for r in results:
            all_rows.extend(r)

        await browser.close()

    if use_ai_normalize and api_key and all_rows:
        log_cb("Running AI batch normalization on Salary, Location & Seniority...")
        all_rows = ai_normalize_batch(all_rows, provider, api_key)

    return all_rows