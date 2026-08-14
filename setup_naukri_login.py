#!/usr/bin/env python3
"""
One-time Naukri login helper.

Run this script to open Chrome with the persistent Naukri profile, log in
manually, then close the window. Subsequent runs of the job agent will reuse
those saved cookies.

Usage:
    python3 setup_naukri_login.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from selenium import webdriver
from selenium.webdriver.chrome.options import Options

PROFILE_DIR = os.path.join(os.path.dirname(__file__), "chrome_profiles", "naukri")
os.makedirs(PROFILE_DIR, exist_ok=True)

# Clean up any stale LOCK files before starting
for root, _dirs, files in os.walk(PROFILE_DIR):
    for fname in files:
        if fname == "LOCK":
            try:
                os.remove(os.path.join(root, fname))
            except OSError:
                pass
for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
    p = os.path.join(PROFILE_DIR, name)
    if os.path.exists(p) or os.path.islink(p):
        try:
            os.remove(p)
        except OSError:
            pass

opts = Options()
opts.add_argument(f"--user-data-dir={PROFILE_DIR}")
opts.add_argument("--no-sandbox")
opts.add_argument("--disable-dev-shm-usage")
opts.add_argument("--window-size=1200,800")
opts.add_argument("--no-restore-last-session")
opts.add_argument("--disable-session-crashed-bubble")

print(f"Opening Naukri profile at: {PROFILE_DIR}")
print("Log in to Naukri in the browser window, then close it.")
print("Your session cookies will be saved automatically.\n")

driver = webdriver.Chrome(options=opts)
driver.get("https://www.naukri.com/nlogin/login")

input("Press Enter here AFTER you have logged in and the browser shows your Naukri feed...")

driver.quit()
print("Done. Naukri profile saved. You can now run the job agent.")
