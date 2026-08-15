#!/usr/bin/env python3
"""Diagnostic v2: click Oracle 'Apply Now', dump the apply-form fields."""
import os, sys, time, logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
for n in ("urllib3","selenium","httpx","httpcore"):
    logging.getLogger(n).setLevel(logging.WARNING)
log = logging.getLogger("diag2")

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

main = d.current_window_handle
before = set(d.window_handles)
for b in d.find_elements(By.XPATH, "//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'company site')]"):
    b.click(); break
time.sleep(4)
new = [h for h in d.window_handles if h not in before]
if new: d.switch_to.window(new[-1])
time.sleep(4)
log.info("landing url: %s", d.current_url)

# Click Oracle apply-now-button.
clicked = False
for sel in ["button.apply-now-button", "a.apply-now-button"]:
    for b in d.find_elements(By.CSS_SELECTOR, sel):
        try:
            if b.is_displayed():
                d.execute_script("arguments[0].scrollIntoView({block:'center'});", b); time.sleep(0.4)
                b.click(); clicked = True; log.info("clicked %s", sel); break
        except Exception as e:
            log.info("click err %s", e)
    if clicked: break
if not clicked:
    log.info("apply-now-button not found; trying text")
    for el in d.find_elements(By.XPATH, "//*[normalize-space(text())='Apply Now' or normalize-space(text())='Apply']"):
        try:
            if el.is_displayed(): el.click(); clicked=True; log.info("clicked text apply"); break
        except Exception: pass
time.sleep(6)
# A new tab may open for the apply flow.
allh = d.window_handles
if len(allh) > 1:
    d.switch_to.window(allh[-1]); time.sleep(3)
log.info("post-apply url: %s", d.current_url)
log.info("windows: %d", len(d.window_handles))

def dump():
    log.info("=== FORM DUMP url=%s ===", d.current_url)
    inps = d.find_elements(By.CSS_SELECTOR, "input, textarea, select")
    log.info("input/textarea/select count: %d", len(inps))
    for i, e in enumerate(inps[:40]):
        try:
            if not e.is_displayed(): continue
            log.info("  [%d] tag=%s type=%s name=%r id=%r aria=%r dai=%r ph=%r",
                     i, e.tag_name, e.get_attribute("type"), e.get_attribute("name"),
                     e.get_attribute("id"), e.get_attribute("aria-label"),
                     e.get_attribute("data-automation-id"), e.get_attribute("placeholder"))
        except Exception: pass
    cbs = d.find_elements(By.CSS_SELECTOR, "input[type='checkbox'], [role='checkbox']")
    log.info("checkbox-like: %d", len(cbs))
    for i, cb in enumerate(cbs[:15]):
        try:
            near = d.execute_script("var e=arguments[0].closest('div,li,label,fieldset');return e?e.innerText.slice(0,100):'';", cb)
            log.info("  cb[%d] disp=%s id=%r near=%r", i, cb.is_displayed(), cb.get_attribute("id"), near)
        except Exception: pass
    btns = d.find_elements(By.CSS_SELECTOR, "button, input[type='submit'], a.button")
    log.info("buttons: %d (visible text)", len(btns))
    for b in btns[:25]:
        try:
            if b.is_displayed() and (b.text or "").strip():
                log.info("  btn: %r dai=%r", b.text.strip()[:40], b.get_attribute("data-automation-id"))
        except Exception: pass
    fi = d.find_elements(By.CSS_SELECTOR, "input[type='file']")
    log.info("file inputs: %d", len(fi))

for fr in ["main"] + [f"if{i}" for i in range(len(d.find_elements(By.TAG_NAME,'iframe')))]:
    try:
        if fr == "main":
            d.switch_to.default_content()
        else:
            d.switch_to.default_content()
            frs = d.find_elements(By.TAG_NAME,'iframe')
            idx = int(fr[2:])
            if idx < len(frs): d.switch_to.frame(frs[idx])
        log.info("--- frame %s ---", fr)
        dump()
    except Exception as e:
        log.info("frame %s err %s", fr, e)
d.switch_to.default_content()

try:
    with open("logs/akamai_form.html","w") as f: f.write(d.page_source)
    log.info("saved logs/akamai_form.html (%d)", len(d.page_source))
except Exception as e: log.info("save err %s", e)

log.info("inspect 30s")
time.sleep(30)
d.quit()
log.info("done")
