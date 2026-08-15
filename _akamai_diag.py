#!/usr/bin/env python3
"""Diagnostic: reach Akamai company-site apply page, dump checkbox DOM."""
import os, sys, time, logging, json
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
for n in ("urllib3","selenium","httpx","httpcore"):
    logging.getLogger(n).setLevel(logging.WARNING)
log = logging.getLogger("diag")

import naukri_langgraph as A
from scrapers import naukri_scraper as nk
from selenium.webdriver.common.by import By

JID = int(sys.argv[1]) if len(sys.argv) > 1 else 958

nk._reset_run_state()
d = nk.build_driver(headless=False)
assert nk.login(d, os.getenv("NAUKRI_EMAIL",""), os.getenv("NAUKRI_PASSWORD","")), "login failed"
log.info("login OK")
det = A._job_detail(JID)
d.get(det["canonical_url"] or det["url"]); time.sleep(3)
log.info("opened naukri job: %s", det["title"])

main = d.current_window_handle
before = set(d.window_handles)
btns = d.find_elements(By.XPATH, "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'company site')]")
log.info("company-site buttons found: %d", len(btns))
if btns:
    btns[0].click(); time.sleep(4)
new = [h for h in d.window_handles if h not in before]
if new:
    d.switch_to.window(new[-1])
time.sleep(3)
log.info("external URL: %s", d.current_url)

def dump(ctx_label):
    log.info("---- checkbox dump [%s] url=%s ----", ctx_label, d.current_url)
    cbs = d.find_elements(By.CSS_SELECTOR, "input[type='checkbox'], [role='checkbox']")
    log.info("checkbox-like elements: %d", len(cbs))
    for i, cb in enumerate(cbs):
        try:
            html = cb.get_attribute("outerHTML")[:200]
            disp = cb.is_displayed()
            fid = cb.get_attribute("id")
            near = d.execute_script("var e=arguments[0].closest('div,li,label,fieldset');return e?e.innerText.slice(0,120):'';", cb)
            log.info("[%d] disp=%s id=%s\n    html=%s\n    near=%r", i, disp, fid, html, near)
        except Exception as e:
            log.info("[%d] err %s", i, e)
    ifr = d.find_elements(By.TAG_NAME, "iframe")
    log.info("iframes on page: %d", len(ifr))

dump("landing")
# Try to advance toward the application/account form.
for label in ["apply","apply manually","create account","sign up","autofill with resume","apply with"]:
    try:
        el = d.find_element(By.XPATH, f"//*[contains(translate(text(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'{label}')]")
        if el.is_displayed():
            log.info("clicking '%s'", label); el.click(); time.sleep(4); break
    except Exception:
        continue
dump("after-advance")

# Save full page source for offline inspection.
try:
    with open("logs/akamai_page.html","w") as f:
        f.write(d.page_source)
    log.info("saved page source to logs/akamai_page.html (%d bytes)", len(d.page_source))
except Exception as e:
    log.info("save fail %s", e)

log.info("inspect 30s...")
time.sleep(30)
d.quit()
log.info("diag done")
