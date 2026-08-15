#!/usr/bin/env python3
"""Diagnostic: open one eligible Naukri one-click job, click Apply, dump the
chatbot drawer HTML so we can build a correct step-by-step handler. Does NOT
submit anything sensitive; just reveals the DOM structure."""
import os, time, json
_ENV = os.path.join(os.path.dirname(__file__), "config", ".env")
for _l in open(_ENV):
    _l=_l.strip()
    if _l and not _l.startswith("#") and "=" in _l:
        k,v=_l.split("=",1); os.environ.setdefault(k.strip(),v.strip())
import db.store as store
import scrapers.naukri_scraper as nk
from selenium.webdriver.common.by import By

c=store.get_conn()
row=c.execute("SELECT id,source_job_id,canonical_url,title,company FROM jobs "
   "WHERE portal='naukri' AND eligibility_status='ELIGIBLE' AND application_status='NOT_STARTED' "
   "AND application_method='ONE_CLICK' ORDER BY match_score DESC LIMIT 1").fetchone()
c.close()
print("target:", row)
d=nk.build_driver(headless=False)
assert nk.login(d, os.getenv("NAUKRI_EMAIL",""), os.getenv("NAUKRI_PASSWORD",""))
d.get(row[2])
time.sleep(3)
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
try:
    btn=WebDriverWait(d,12).until(EC.element_to_be_clickable((By.ID,"apply-button")))
except Exception:
    btns=d.find_elements(By.XPATH,"//button[contains(translate(.,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'apply')]")
    btn=btns[0] if btns else None
print("apply btn:", btn.text if btn else None)
if btn: btn.click()
time.sleep(4)
# Dump any chatbot drawer
for sel in [".chatbot_DrawerContentWrapper",".chatbot_Drawer","[class*='chatbot']","[class*='Drawer']"]:
    els=d.find_elements(By.CSS_SELECTOR,sel)
    if els:
        print(f"\n===== FOUND {sel} ({len(els)}) =====")
        print(els[0].get_attribute("outerHTML")[:4000])
        break
else:
    print("\nNO chatbot drawer. Body tail:")
    print(d.find_element(By.TAG_NAME,"body").text[:600])
nk._capture_evidence(d,"DIAG_"+str(row[1]))
print("\nURL:", d.current_url)
time.sleep(1)
d.quit()
