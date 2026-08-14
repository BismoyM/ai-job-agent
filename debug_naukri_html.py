#!/usr/bin/env python3
"""Diagnostic: dump Naukri page source at t=0, t=5s, t=20s to see what's available."""
import sys, os, time, re
sys.path.insert(0, os.path.dirname(__file__))

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

PROFILE_DIR = os.path.join(os.path.dirname(__file__), "chrome_profiles", "naukri")
URL = "https://www.naukri.com/network-test-engineer-jobs?experience=3"

opts = Options()
opts.add_argument(f"--user-data-dir={PROFILE_DIR}")
opts.add_argument("--no-sandbox")
opts.add_argument("--disable-dev-shm-usage")
opts.add_argument("--disable-blink-features=AutomationControlled")
opts.add_experimental_option("excludeSwitches", ["enable-automation"])
opts.add_experimental_option("useAutomationExtension", False)
opts.add_argument(
    "--user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)
# NOT headless so we can see the browser

driver = webdriver.Chrome(options=opts)
driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
    "source": """
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        Object.defineProperty(navigator, 'plugins', {get: () => [
            {name: 'Chrome PDF Plugin'}, {name: 'Chrome PDF Viewer'},
            {name: 'Native Client'}
        ]});
        Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
        window.chrome = {runtime: {}, loadTimes: function(){}, csi: function(){}};
    """
})
driver.set_page_load_timeout(30)

try:
    print(f"Loading: {URL}")
    driver.get(URL)

    # Wait for readyState
    WebDriverWait(driver, 30).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )
    t0 = time.time()
    print(f"readyState=complete. Title: {driver.title[:80]}")

    # Snapshot at t=0
    src0 = driver.page_source
    with open("/tmp/naukri_src_t0.html", "w") as f:
        f.write(src0)
    print(f"t=0: saved {len(src0)} chars to /tmp/naukri_src_t0.html")

    # Count anchors at t=0
    anchors_t0 = driver.find_elements(By.TAG_NAME, "a")
    hrefs_t0 = [a.get_attribute("href") or "" for a in anchors_t0[:20]]
    print(f"t=0: {len(anchors_t0)} anchors. First 10 naukri hrefs:")
    for h in [x for x in hrefs_t0 if "naukri" in x][:10]:
        print(f"  {h[:120]}")

    # Check regex at t=0
    JOB_URL_RE = re.compile(
        r'https?://www\.naukri\.com/'
        r'(?:job-listings-[^\s"\'<>&\\]+|[^\s"\'<>&\\]+-jobs-in-[^\s"\'<>&\\]+|'
        r'[^\s"\'<>&\\]+-jobs[^\s"\'<>&\\]*)'
    )
    regex_t0 = list(dict.fromkeys(JOB_URL_RE.findall(src0)))
    print(f"t=0 regex matches: {len(regex_t0)}")
    for u in regex_t0[:5]:
        print(f"  {u[:120]}")

    # Look for any naukri.com URLs in source
    all_naukri_urls = re.findall(r'https?://www\.naukri\.com/[^\s"\'<>&\\]{5,}', src0)
    all_naukri_urls = list(dict.fromkeys(all_naukri_urls))
    print(f"\nt=0: ALL naukri.com URLs in source ({len(all_naukri_urls)} unique):")
    for u in all_naukri_urls[:30]:
        print(f"  {u[:140]}")

    # Check for __NEXT_DATA__ or similar embedded JSON
    if "__NEXT_DATA__" in src0:
        idx = src0.find("__NEXT_DATA__")
        print(f"\n__NEXT_DATA__ found at index {idx}. Snippet:")
        print(src0[idx:idx+500])
    elif "window.__data" in src0.lower():
        idx = src0.lower().find("window.__data")
        print(f"\nwindow.__data found at index {idx}. Snippet:")
        print(src0[idx:idx+500])
    else:
        print("\nNo __NEXT_DATA__ or window.__data found in page source")
        # Look for any script tag with job data
        script_matches = re.findall(r'<script[^>]*>(.*?)</script>', src0, re.DOTALL)
        for i, s in enumerate(script_matches):
            if "job" in s.lower() and len(s) > 100:
                print(f"\nScript {i} (len={len(s)}) has 'job':")
                print(s[:300])
                break

    # Wait 5 more seconds and check again
    print(f"\n--- Waiting 5s (t=5s total) ---")
    time.sleep(5)
    src5 = driver.page_source
    with open("/tmp/naukri_src_t5.html", "w") as f:
        f.write(src5)
    anchors_t5 = driver.find_elements(By.TAG_NAME, "a")
    regex_t5 = list(dict.fromkeys(JOB_URL_RE.findall(src5)))
    print(f"t=5s: {len(anchors_t5)} anchors, {len(regex_t5)} regex matches, src={len(src5)} chars")
    for h in regex_t5[:5]:
        print(f"  {h[:120]}")

    # Check if any job-card selectors exist
    card_css = ".srp-jobtuple-wrapper, .jobTuple, .cust-job-tuple, [data-job-id]"
    cards = driver.find_elements(By.CSS_SELECTOR, card_css)
    print(f"t=5s: job-card CSS selector found {len(cards)} elements")

    # Scroll and wait 10 more seconds
    print(f"\n--- Scrolling + waiting 10s (t=15s total) ---")
    driver.execute_script("window.scrollBy(0, 800);")
    time.sleep(10)
    src15 = driver.page_source
    anchors_t15 = driver.find_elements(By.TAG_NAME, "a")
    naukri_hrefs_t15 = []
    for a in anchors_t15:
        h = a.get_attribute("href") or ""
        if "naukri.com" in h:
            naukri_hrefs_t15.append(h)
    print(f"t=15s: {len(anchors_t15)} anchors, {len(naukri_hrefs_t15)} naukri hrefs")
    for h in naukri_hrefs_t15[:15]:
        print(f"  {h[:120]}")
    cards15 = driver.find_elements(By.CSS_SELECTOR, card_css)
    print(f"t=15s: job-card CSS found {len(cards15)} elements")
    regex_t15 = list(dict.fromkeys(JOB_URL_RE.findall(src15)))
    print(f"t=15s: {len(regex_t15)} regex matches")
    for h in regex_t15[:5]:
        print(f"  {h[:120]}")

    with open("/tmp/naukri_src_t15.html", "w") as f:
        f.write(src15)
    print("Saved /tmp/naukri_src_t15.html")

    # Try JavaScript extraction
    print("\n--- JS extraction ---")
    try:
        js_links = driver.execute_script("""
            var links = [];
            document.querySelectorAll('a[href]').forEach(function(a) {
                var h = a.href;
                if (h && h.indexOf('naukri.com') !== -1) links.push(h);
            });
            return links;
        """)
        print(f"JS querySelectorAll found {len(js_links)} naukri hrefs:")
        for h in js_links[:15]:
            print(f"  {h[:120]}")
    except Exception as e:
        print(f"JS error: {e}")

finally:
    driver.quit()
    print("\nDone.")
