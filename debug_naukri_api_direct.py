#!/usr/bin/env python3
"""
Use the running Chrome profile's cookies to call Naukri API directly via requests.
Reads cookies from the Chrome profile's Cookies SQLite DB.
"""
import sys, os, sqlite3, shutil, time, json, re, tempfile

API_URL = (
    "https://www.naukri.com/jobapi/v3/search"
    "?noOfResults=20&keyword=network%20test%20engineer"
    "&searchType=adv&urlType=search_by_keyword&experience=3"
    "&k=network-test-engineer-jobs&seoKey=network-test-engineer-jobs"
    "&pageNo=1&src=jobsearchDesk"
)

PROFILE_DIR = os.path.join(os.path.dirname(__file__), "chrome_profiles", "naukri")
COOKIE_DB = os.path.join(PROFILE_DIR, "Default", "Cookies")

if not os.path.exists(COOKIE_DB):
    # Try Network directory (newer Chrome)
    COOKIE_DB = os.path.join(PROFILE_DIR, "Default", "Network", "Cookies")

print(f"Cookie DB: {COOKIE_DB}")
print(f"Exists: {os.path.exists(COOKIE_DB)}")

try:
    import requests
except ImportError:
    print("requests not installed, using urllib")
    requests = None

# Copy the cookie db to a temp file (Chrome locks the original)
with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
    tmpdb = tf.name

shutil.copy2(COOKIE_DB, tmpdb)

# Read cookies from SQLite
conn = sqlite3.connect(tmpdb)
cur = conn.cursor()
try:
    cur.execute("SELECT host_key, name, value FROM cookies WHERE host_key LIKE '%naukri%'")
    rows = cur.fetchall()
    print(f"\nFound {len(rows)} naukri cookies:")
    cookie_dict = {}
    for host, name, value in rows:
        if value:  # Skip encrypted cookies (empty value means encrypted)
            cookie_dict[name] = value
            print(f"  {host} | {name} = {value[:60]}")
        else:
            print(f"  {host} | {name} = [ENCRYPTED]")
finally:
    conn.close()
    os.unlink(tmpdb)

if not cookie_dict:
    print("\nAll cookies are encrypted (Chrome 127+ uses AES-256-GCM). Cannot read without decryption key.")
    print("Use the Selenium approach instead.")
else:
    print(f"\nUsable cookies: {list(cookie_dict.keys())}")

    if requests:
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36",
            "appid": "109",
            "systemid": "109",
            "gid": "LOCATION,INDUSTRY,EDUCATION,FAREA_ROLE",
            "Content-Type": "application/json",
            "Referer": "https://www.naukri.com/network-test-engineer-jobs?experience=3",
        }
        resp = requests.get(API_URL, cookies=cookie_dict, headers=headers, timeout=30)
        print(f"\nAPI response: {resp.status_code}")
        print(f"Body: {resp.text[:2000]}")
