#!/usr/bin/env python3
"""Capture complete Naukri jobapi v3 response to check if jobDetails is empty."""
import sys, os, time, json, re

# Clean up profile locks first
PROFILE_DIR = os.path.join(os.path.dirname(__file__), "chrome_profiles", "naukri")
for lock in ["SingletonLock", "SingletonCookie", "SingletonSocket"]:
    p = os.path.join(PROFILE_DIR, lock)
    if os.path.exists(p):
        try:
            os.remove(p)
        except Exception:
            pass

sys.path.insert(0, os.path.dirname(__file__))
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait

opts = Options()
opts.add_argument(f"--user-data-dir={PROFILE_DIR}")
opts.add_argument("--no-sandbox")
opts.add_argument("--disable-dev-shm-usage")
opts.add_argument("--disable-blink-features=AutomationControlled")
opts.add_argument("--disable-gpu")
opts.add_experimental_option("excludeSwitches", ["enable-automation"])
opts.add_experimental_option("useAutomationExtension", False)
opts.add_argument(
    "--user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)

driver = webdriver.Chrome(options=opts)

# Capture full jobapi response (no truncation)
driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
    "source": """
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        const _origFetch = window.fetch;
        window._jobApiFull = null;
        window._jobApiUrl = null;
        window.fetch = async function(...args) {
            const url = args[0] instanceof Request ? args[0].url : String(args[0]);
            const resp = await _origFetch.apply(this, args);
            if (url.includes('jobapi/v3/search') || url.includes('jobapi/v4')) {
                const clone = resp.clone();
                clone.text().then(body => {
                    window._jobApiFull = body;
                    window._jobApiUrl = url;
                }).catch(() => {});
            }
            return resp;
        };
    """
})

try:
    driver.get("https://www.naukri.com/network-test-engineer-jobs?experience=3")
    WebDriverWait(driver, 30).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )
    print(f"Title: {driver.title[:80]}")

    # Wait for API calls to complete
    time.sleep(12)

    api_url = driver.execute_script("return window._jobApiUrl;")
    api_body = driver.execute_script("return window._jobApiFull;")

    print(f"API URL: {api_url}")
    if api_body:
        print(f"API body length: {len(api_body)}")
        try:
            data = json.loads(api_body)
            print(f"noOfJobs: {data.get('noOfJobs', 'NOT FOUND')}")
            job_details = data.get("jobDetails", data.get("jobs", []))
            print(f"jobDetails count: {len(job_details)}")
            for j in job_details[:5]:
                title = j.get("title", "")
                company = j.get("companyName", j.get("company", ""))
                jd_url = j.get("jdURL", j.get("jobDetailUrl", j.get("jdUrl", "")))
                job_id = j.get("jobId", j.get("id", ""))
                print(f"  {title} | {company} | id={job_id}")
                print(f"    url: {jd_url[:120]}")

            # Show ALL keys in the response
            print(f"\nTop-level keys: {list(data.keys())}")
        except json.JSONDecodeError as e:
            print(f"JSON error: {e}")
            print(f"Body first 1000: {api_body[:1000]}")
    else:
        print("No jobapi response captured!")

        # Check what fetches happened
        all_fetches = driver.execute_script("""
            var log = [];
            // Check if original fetch was overridden
            return typeof window._jobApiFull;
        """)
        print(f"_jobApiFull type: {all_fetches}")

finally:
    driver.quit()
    print("\nDone.")
