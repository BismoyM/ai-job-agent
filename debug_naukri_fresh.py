#!/usr/bin/env python3
"""
Test with a completely fresh Chrome profile + regular Selenium.
Check if Naukri returns jobDetails or if Akamai blocks it regardless.
"""
import os, sys, time, json, re, tempfile
sys.path.insert(0, os.path.dirname(__file__))

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

# Fresh temp profile — no naukri cookies
tmpdir = tempfile.mkdtemp(prefix="naukri_fresh_")
print(f"Fresh profile: {tmpdir}", flush=True)

opts = Options()
opts.add_argument(f"--user-data-dir={tmpdir}")
opts.add_argument("--no-sandbox")
opts.add_argument("--disable-dev-shm-usage")
opts.add_argument("--disable-gpu")
opts.add_argument("--window-size=1400,900")
opts.add_argument("--disable-blink-features=AutomationControlled")
opts.add_experimental_option("excludeSwitches", ["enable-automation"])
opts.add_experimental_option("useAutomationExtension", False)
opts.add_argument(
    "--user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)

driver = webdriver.Chrome(options=opts)
print("Chrome started OK", flush=True)

# Intercept fetch to capture API response
driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
    "source": """
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        Object.defineProperty(navigator, 'plugins', {get: () => [
            {name: 'Chrome PDF Plugin'}, {name: 'Chrome PDF Viewer'}, {name: 'Native Client'}
        ]});
        Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
        window.chrome = {runtime: {}, loadTimes: function(){}, csi: function(){}};

        const _origFetch = window.fetch;
        window._apiResponses = [];
        window.fetch = async function(...args) {
            const url = args[0] instanceof Request ? args[0].url : String(args[0]);
            const resp = await _origFetch.apply(this, args);
            if (url.includes('jobapi') || url.includes('jobdetail')) {
                const clone = resp.clone();
                clone.text().then(body => {
                    window._apiResponses.push({url: url.substring(0, 200), body: body});
                }).catch(() => {});
            }
            return resp;
        };
    """
})

try:
    url = "https://www.naukri.com/network-test-engineer-jobs?experience=3"
    print(f"Loading: {url}", flush=True)
    driver.get(url)
    WebDriverWait(driver, 20).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )
    time.sleep(12)

    title = driver.title
    print(f"Title: {title[:80]}", flush=True)

    responses = driver.execute_script("return window._apiResponses || [];")
    print(f"Captured {len(responses)} API responses", flush=True)

    for item in responses:
        url_str = item.get("url", "")
        body = item.get("body", "")
        print(f"\nURL: {url_str[:150]}", flush=True)
        print(f"Body length: {len(body)}", flush=True)
        try:
            data = json.loads(body)
            print(f"noOfJobs: {data.get('noOfJobs', 'NOT FOUND')}", flush=True)
            job_details = data.get("jobDetails", data.get("jobs", []))
            print(f"jobDetails count: {len(job_details)}", flush=True)
            for j in job_details[:3]:
                t = j.get("title", "")
                c = j.get("companyName", "")
                u = j.get("jdURL", j.get("jobDetailUrl", ""))
                print(f"  {t} | {c} | {u[:80]}")
            print(f"Keys: {list(data.keys())[:10]}")
        except Exception as e:
            print(f"Not JSON or error: {e}")
            print(f"Body preview: {body[:300]}")

    # Check DOM anchors
    anchors = driver.find_elements(By.TAG_NAME, "a")
    job_hrefs = []
    for a in anchors:
        try:
            href = a.get_attribute("href") or ""
            if "naukri.com" in href and any(k in href for k in ["job-listing", "/jobs/", "-jobs-in-"]):
                job_hrefs.append(href)
        except Exception:
            pass
    print(f"\nJob hrefs in DOM: {len(job_hrefs)}", flush=True)
    for h in job_hrefs[:5]:
        print(f"  {h[:100]}")

    # Check jobId in page source
    src = driver.page_source
    job_ids = re.findall(r'"jobId"\s*:\s*(\d+)', src)
    print(f"jobId in page source: {len(job_ids)}", flush=True)

finally:
    driver.quit()
    import shutil
    shutil.rmtree(tmpdir, ignore_errors=True)
    print("Done.")
