#!/usr/bin/env python3
"""Fetch Naukri's job search API directly via the browser and extract job URLs."""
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

# Intercept fetch to capture the exact URL + response
driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
    "source": """
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        const _origFetch = window.fetch;
        window._apiCapture = {};
        window.fetch = async function(...args) {
            const url = args[0] instanceof Request ? args[0].url : String(args[0]);
            const resp = await _origFetch.apply(this, args);
            if (url.includes('jobapi')) {
                const clone = resp.clone();
                clone.text().then(body => {
                    window._apiCapture[url] = body.substring(0, 5000);
                }).catch(() => {});
            }
            return resp;
        };
    """
})

try:
    # Load homepage first to get cookies/session active
    driver.get("https://www.naukri.com/mnjuser/homepage")
    WebDriverWait(driver, 30).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )
    print(f"Homepage title: {driver.title[:60]}")
    time.sleep(2)

    # Now load the search URL
    search_url = "https://www.naukri.com/network-test-engineer-jobs?experience=3"
    driver.get(search_url)
    WebDriverWait(driver, 30).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )
    print(f"Search page title: {driver.title[:80]}")

    # Wait for API calls
    time.sleep(8)

    # Get captured API responses
    captures = driver.execute_script("return window._apiCapture || {};")
    print(f"\nAPI captures: {len(captures)} endpoints")
    for url, body in captures.items():
        print(f"\nURL: {url[:200]}")
        print(f"Body (first 2000 chars): {body[:2000]}")

    # Also try calling the API directly via browser's fetch
    print("\n\n--- Direct API call via browser fetch ---")
    api_url = (
        "https://www.naukri.com/jobapi/v3/search"
        "?noOfResults=20&keyword=network%20test%20engineer"
        "&searchType=adv&urlType=search_by_keyword&experience=3"
        "&k=network-test-engineer-jobs&seoKey=network-test-engineer-jobs"
        "&pageNo=1&src=jobsearchDesk"
    )
    result = driver.execute_script(f"""
        return fetch("{api_url}", {{
            headers: {{
                "appid": "109",
                "systemid": "109",
                "gid": "LOCATION,INDUSTRY,EDUCATION,FAREA_ROLE",
                "Content-Type": "application/json",
            }},
            credentials: "include"
        }})
        .then(r => r.json())
        .then(data => JSON.stringify(data).substring(0, 5000))
        .catch(e => "ERROR: " + e.message);
    """)

    # Wait for async result
    time.sleep(5)
    result2 = driver.execute_script("""
        return window._fetchResult || 'not set';
    """)

    # Try synchronous approach via executeScript with callback
    try:
        api_data = driver.execute_async_script(f"""
            var callback = arguments[arguments.length - 1];
            fetch("{api_url}", {{
                headers: {{
                    "appid": "109",
                    "systemid": "109",
                    "gid": "LOCATION,INDUSTRY,EDUCATION,FAREA_ROLE",
                    "Content-Type": "application/json",
                }},
                credentials: "include"
            }})
            .then(r => r.text())
            .then(body => callback(body.substring(0, 8000)))
            .catch(e => callback("ERROR: " + e.message));
        """)
        print(f"Direct API response ({len(api_data)} chars):")
        print(api_data[:3000])
    except Exception as e:
        print(f"Direct API error: {e}")

finally:
    driver.quit()
    print("\nDone.")
