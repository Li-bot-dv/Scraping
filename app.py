import asyncio
import json
import os
import sys
import pandas as pd
import streamlit as st
from pathlib import Path
from crawler import run_selected_sitemaps

st.set_page_config(page_title="AI Job Board Crawler", layout="wide")
st.title("AI Job Board Crawler (Vietnam Job Sites)")

sitemaps_path = Path(__file__).parent / "sitemaps.json"
with open(sitemaps_path, "r", encoding="utf-8-sig") as f:
    sitemaps = json.load(f)

is_headless_env = sys.platform.startswith("linux") and not os.environ.get("DISPLAY")

with st.sidebar:
    st.header("Crawler Settings")
    concurrency = st.slider(
        "Parallel Browser Tabs",
        min_value=1,
        max_value=6,
        value=2 if is_headless_env else 3,
    )
    if is_headless_env:
        headless = st.checkbox(
            "Headless Mode (required on Streamlit Cloud / headless Linux)",
            value=True,
            disabled=True,
        )
    else:
        headless = st.checkbox(
            "Headless Mode (uncheck if Cloudflare blocks ITViec/TopCV)",
            value=False,
        )

    st.divider()
    st.header("AI Settings")
    provider = st.selectbox("AI Provider", ["Gemini", "OpenAI"])
    api_key = st.text_input(f"{provider} API Key", type="password")
    use_ai_fallback = st.checkbox("AI Fallback when CSS breaks (e.g., VietnamWorks / ITViec Salary)", value=True)
    use_ai_normalize = st.checkbox("AI Normalize Salary / City / Seniority", value=False)

st.subheader("Select Job Boards to Crawl")
col1, col2 = st.columns(2)
selected = []
for idx, item in enumerate(sitemaps):
    target_col = col1 if item["category"] == "Mass" else col2
    with target_col:
        default_checked = idx == 0
        if st.checkbox(f"{item['name']} ({len(item['config']['startUrl'])} URLs)", value=default_checked, key=item["config"]["_id"]):
            selected.append(item)

uploaded = st.file_uploader("Or upload an additional Web Scraper JSON", type=["json"])
if uploaded:
    extra = json.load(uploaded)
    selected.append({"name": extra.get("_id", "Custom"), "category": "Custom", "config": extra})

if st.button("Start Crawling", type="primary", disabled=len(selected) == 0):
    log_box = st.empty()
    logs = []

    def add_log(msg: str):
        logs.append(msg)
        log_box.text_area("Live Logs", "\n".join(logs[-15:]), height=220)

    rows = []
    with st.spinner("Crawling selected job boards..."):
        try:
            rows = asyncio.run(
                run_selected_sitemaps(
                    selected_entries=selected,
                    concurrency=concurrency,
                    headless=headless,
                    use_ai_fallback=use_ai_fallback,
                    use_ai_normalize=use_ai_normalize,
                    provider=provider,
                    api_key=api_key,
                    log_cb=add_log,
                )
            )
        except Exception as exc:
            add_log(f"Fatal error: {exc}")
            st.error(f"Crawler failed: {exc}")
            st.stop()

    if rows:
        df = pd.DataFrame(rows)
        ordered_cols = [
            "Sitemap", "Category", "Company", "Job Title", "Salary", "Salary_Clean",
            "Location", "City_Clean", "Seniority", "Seniority_Clean", "Post Date",
            "Function", "Skills", "Job Description", "Job Requirement", "Welfare", "Source_URL"
        ]
        final_cols = [c for c in ordered_cols if c in df.columns] + [c for c in df.columns if c not in ordered_cols]
        df = df[final_cols]

        st.success(f"Completed! Extracted {len(df)} jobs across {len(selected)} config(s).")
        st.dataframe(df, use_container_width=True)

        csv_bytes = df.to_csv(index=False).encode("utf-8-sig")
        st.download_button(
            label="Download Unified CSV (Excel-Ready)",
            data=csv_bytes,
            file_name="jobs_export.csv",
            mime="text/csv",
        )
    else:
        st.warning("No jobs extracted. If blocked by Cloudflare, try unchecking 'Headless Mode' and lowering Parallel Tabs to 2.")