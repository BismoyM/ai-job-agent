#!/usr/bin/env python3
"""Monitor XHR/fetch calls Naukri makes — inject interceptor to log API calls."""
import sys, os, time
sys.path.insert(0, os.path.dirname(__file__))

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

PROFILE_DIR = os.path.join(os.path.dirname(__file__), "chrome_profiles", "naukri")
URL = "https://www.naukri.com/network-test-engineer-jobs?experience=3"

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
driver.set_page_load_timeout(30)

# Inject XHR/fetch interceptor + webdriver hide BEFORE any page loads
driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
    "source": """
        // Hide webdriver
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        window.chrome = {runtime: {}, loadTimes: function(){}, csi: function(){}};

        // Intercept fetch to log all URLs
        const _origFetch = window.fetch;
        window._fetchLog = [];
        window.fetch = function(...args) {
            const url = args[0] instanceof Request ? args[0].url : String(args[0]);
            window._fetchLog.push(url);
            return _origFetch.apply(this, args);
        };

        // Intercept XHR
        const _origOpen = XMLHttpRequest.prototype.open;
        window._xhrLog = [];
        XMLHttpRequest.prototype.open = function(method, url, ...rest) {
            window._xhrLog.push(url);
            return _origOpen.call(this, method, url, ...rest);
        };
    """
})

try:
    print(f"Loading: {URL}")
    driver.get(URL)

    WebDriverWait(driver, 30).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )
    print(f"t=0 readyState=complete. Title: {driver.title[:80]}")
    print(f"Current URL: {driver.current_url[:120]}")

    # Wait 5s then check network calls
    time.sleep(5)
    fetch_log = driver.execute_script("return window._fetchLog || [];")
    xhr_log = driver.execute_script("return window._xhrLog || [];")
    print(f"\nt=5s: {len(fetch_log)} fetch calls, {len(xhr_log)} XHR calls")

    print("\nFetch calls:")
    for u in fetch_log[:30]:
        print(f"  {u[:150]}")
    print("\nXHR calls:")
    for u in xhr_log[:30]:
        print(f"  {u[:150]}")

    # Wait more
    time.sleep(10)
    fetch_log2 = driver.execute_script("return window._fetchLog || [];")
    xhr_log2 = driver.execute_script("return window._xhrLog || [];")
    print(f"\nt=15s: {len(fetch_log2)} fetch, {len(xhr_log2)} XHR")
    print("\nAll fetches:")
    for u in fetch_log2[:50]:
        print(f"  {u[:150]}")

    # Check anchors
    anchors = driver.find_elements(By.TAG_NAME, "a")
    naukri_hrefs = [a.get_attribute("href") or "" for a in anchors if "naukri.com" in (a.get_attribute("href") or "")]
    print(f"\nt=15s: {len(anchors)} total anchors, {len(naukri_hrefs)} naukri hrefs")
    job_hrefs = [h for h in naukri_hrefs if any(k in h for k in ["job-listing", "/jobs/", "-jobs-in-"])]
    print(f"Job hrefs: {len(job_hrefs)}")
    for h in job_hrefs[:10]:
        print(f"  {h[:120]}")

    # Also try using JS to extract all anchor hrefs
    all_js_hrefs = driver.execute_script("""
        return Array.from(document.querySelectorAll('a[href]')).map(a => a.href)
            .filter(h => h.includes('naukri.com'));
    """)
    print(f"\nJS all naukri hrefs: {len(all_js_hrefs)}")
    for h in all_js_hrefs[:20]:
        print(f"  {h[:120]}")

finally:
    driver.quit()
    print("\nDone.")
