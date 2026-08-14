#!/usr/bin/env python3
"""Test undetected-chromedriver against Naukri to check if bot detection is bypassed."""
import sys, time, re, os, tempfile, json
import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

print("Starting undetected Chrome...", flush=True)

# Use explicit fresh tmpdir to avoid any profile lock issues
tmpdir = tempfile.mkdtemp(prefix="uc_naukri_")
print(f"Using temp profile: {tmpdir}", flush=True)

opts = uc.ChromeOptions()
opts.add_argument(f"--user-data-dir={tmpdir}")
opts.add_argument("--no-sandbox")
opts.add_argument("--disable-dev-shm-usage")
opts.add_argument("--window-size=1400,900")

CD = os.path.expanduser("~/.cache/selenium/chromedriver/mac-arm64/151.0.7922.138/chromedriver")
try:
    driver = uc.Chrome(options=opts, headless=False, version_main=151, driver_executable_path=CD)
    print("Chrome started, title:", driver.title[:40], flush=True)
except Exception as e:
    print(f"FAILED to start: {e}", flush=True)
    sys.exit(1)

try:
    # Intercept fetch to capture jobapi response
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
        "source": """
            const _origFetch = window.fetch;
            window._jobApiFull = null;
            window._jobApiUrl = null;
            window.fetch = async function(...args) {
                const url = args[0] instanceof Request ? args[0].url : String(args[0]);
                const resp = await _origFetch.apply(this, args);
                if (url.includes('jobapi') || url.includes('jobdetail')) {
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

    url = "https://www.naukri.com/network-test-engineer-jobs?experience=3"
    print(f"Loading: {url}", flush=True)
    driver.get(url)

    WebDriverWait(driver, 20).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )
    time.sleep(12)

    title = driver.title
    print(f"Title: {title[:80]}", flush=True)

    api_url = driver.execute_script("return window._jobApiUrl;")
    api_body = driver.execute_script("return window._jobApiFull;")
    print(f"API URL: {api_url}", flush=True)
    if api_body:
        print(f"API body length: {len(api_body)}", flush=True)
        try:
            data = json.loads(api_body)
            print(f"noOfJobs: {data.get('noOfJobs', 'NOT FOUND')}", flush=True)
            job_details = data.get("jobDetails", data.get("jobs", []))
            print(f"jobDetails count: {len(job_details)}", flush=True)
            for j in job_details[:5]:
                t = j.get("title", "")
                c = j.get("companyName", "")
                u = j.get("jdURL", j.get("jobDetailUrl", ""))
                print(f"  {t} | {c} | {u[:80]}")
            print(f"Top-level keys: {list(data.keys())}")
        except Exception as e:
            print(f"JSON error: {e}")
            print(f"Body first 500: {api_body[:500]}")
    else:
        print("No jobapi response captured", flush=True)

    # Count job anchor hrefs
    anchors = driver.find_elements(By.TAG_NAME, "a")
    job_hrefs = []
    for a in anchors:
        try:
            href = a.get_attribute("href") or ""
            if "naukri.com" in href and any(k in href for k in ["job-listing", "/jobs/", "-jobs-in-"]):
                job_hrefs.append(href)
        except Exception:
            pass
    print(f"Job hrefs in DOM: {len(job_hrefs)}", flush=True)
    for h in job_hrefs[:10]:
        print(f"  {h[:100]}")

    # Check page source for job IDs
    src = driver.page_source
    job_ids = re.findall(r'"jobId"\s*:\s*(\d+)', src)
    print(f"jobId in page source: {len(job_ids)}", flush=True)
    if job_ids:
        print(f"  First 5: {job_ids[:5]}")
    print(f"Page source length: {len(src)}", flush=True)

    # Try direct API call from browser context
    print("\n--- Direct API call ---", flush=True)
    try:
        result = driver.execute_async_script("""
            var cb = arguments[arguments.length - 1];
            fetch("https://www.naukri.com/jobapi/v3/search?noOfResults=20&keyword=network+test+engineer&experience=3&k=network-test-engineer-jobs&seoKey=network-test-engineer-jobs&pageNo=1&src=jobsearchDesk", {
                credentials: "include",
                headers: {
                    "appid": "109",
                    "systemid": "109",
                    "gid": "LOCATION,INDUSTRY,EDUCATION,FAREA_ROLE"
                }
            })
            .then(r => r.json())
            .then(data => {
                var jobs = data.jobDetails || data.jobs || [];
                cb(JSON.stringify({total: data.noOfJobs, count: jobs.length, keys: Object.keys(data)}));
            })
            .catch(e => cb("ERROR: " + e.message));
        """)
        print(f"Direct API: {result}", flush=True)
    except Exception as e:
        print(f"Direct API error: {e}", flush=True)

finally:
    try:
        driver.quit()
    except Exception:
        pass
    # Clean up temp dir
    import shutil
    shutil.rmtree(tmpdir, ignore_errors=True)
    print("Done.")
