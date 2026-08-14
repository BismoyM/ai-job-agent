#!/usr/bin/env python3
"""Extract job URLs directly from Naukri's API response via browser."""
import sys, os, time, json, re
sys.path.insert(0, os.path.dirname(__file__))

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait

PROFILE_DIR = os.path.join(os.path.dirname(__file__), "chrome_profiles", "naukri")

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

# Capture ALL jobapi responses in full
driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
    "source": """
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        const _origFetch = window.fetch;
        window._apiResponses = [];
        window.fetch = async function(...args) {
            const url = args[0] instanceof Request ? args[0].url : String(args[0]);
            const resp = await _origFetch.apply(this, args);
            if (url.includes('jobapi') || url.includes('search')) {
                const clone = resp.clone();
                clone.text().then(body => {
                    window._apiResponses.push({url: url, body: body});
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

    # Wait for React + API calls
    time.sleep(10)

    responses = driver.execute_script("return window._apiResponses || [];")
    print(f"\nCaptured {len(responses)} API responses")

    for i, item in enumerate(responses):
        url = item.get("url", "")
        body = item.get("body", "")
        print(f"\n=== Response {i+1} ===")
        print(f"URL: {url[:200]}")
        print(f"Body length: {len(body)}")

        # Try to parse as JSON
        try:
            data = json.loads(body)
            # Look for job listings
            if "jobDetails" in data:
                jobs = data["jobDetails"]
                print(f"Found 'jobDetails' with {len(jobs)} items")
                for j in jobs[:5]:
                    title = j.get("title", "")
                    company = j.get("companyName", j.get("company", ""))
                    jd_url = j.get("jdURL", j.get("jobDetailUrl", ""))
                    job_id = j.get("jobId", j.get("id", ""))
                    print(f"  job: {title} | {company} | id={job_id} | url={jd_url[:100]}")
            elif "jobs" in data:
                jobs = data["jobs"]
                print(f"Found 'jobs' with {len(jobs)} items")
                for j in jobs[:5]:
                    print(f"  job: {json.dumps(j)[:200]}")
            else:
                print(f"Keys: {list(data.keys())[:15]}")
                # Show first 500 chars of body
                print(f"Body preview: {body[:500]}")
        except json.JSONDecodeError:
            print(f"Not JSON. Body preview: {body[:200]}")

    # Try to directly call the API with proper headers via browser
    print("\n\n=== Direct job URL extraction via async fetch ===")
    api_url = (
        "https://www.naukri.com/jobapi/v3/search"
        "?noOfResults=20&keyword=network%20test%20engineer"
        "&searchType=adv&urlType=search_by_keyword&experience=3"
        "&k=network-test-engineer-jobs&seoKey=network-test-engineer-jobs"
        "&pageNo=1&src=jobsearchDesk&location=india&l=india"
    )
    result = driver.execute_async_script(f"""
        var cb = arguments[arguments.length - 1];
        fetch("{api_url}", {{credentials: "include"}})
            .then(r => r.json())
            .then(data => {{
                var jobs = data.jobDetails || data.jobs || [];
                var out = {{total: data.noOfJobs, count: jobs.length, jobs: []}};
                for (var i = 0; i < Math.min(jobs.length, 10); i++) {{
                    var j = jobs[i];
                    out.jobs.push({{
                        title: j.title,
                        company: j.companyName,
                        url: j.jdURL || j.jobDetailUrl,
                        id: j.jobId || j.id
                    }});
                }}
                cb(JSON.stringify(out));
            }})
            .catch(e => cb("ERROR: " + e.message));
    """)
    print(f"Result: {result}")

    if result and not result.startswith("ERROR"):
        try:
            data = json.loads(result)
            print(f"Total jobs: {data.get('total', '?')}")
            print(f"Got {data.get('count', 0)} job details")
            for j in data.get("jobs", []):
                print(f"  {j.get('title', '?')} | {j.get('company', '?')} | {j.get('url', '?')[:80]}")
        except Exception as e:
            print(f"Parse error: {e}")

finally:
    driver.quit()
    print("\nDone.")
