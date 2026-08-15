#!/usr/bin/env python3
import os, time
_ENV = os.path.join(os.path.dirname(__file__), "config", ".env")
for _l in open(_ENV):
    _l=_l.strip()
    if _l and not _l.startswith("#") and "=" in _l:
        k,v=_l.split("=",1); os.environ.setdefault(k.strip(),v.strip())
import db.store as store
import scrapers.naukri_scraper as nk
from selenium.webdriver.common.by import By

c=store.get_conn()
# The job just applied in diag (highest-score eligible one-click)
row=c.execute("SELECT id,source_job_id,canonical_url,title FROM jobs "
   "WHERE portal='naukri' AND eligibility_status='ELIGIBLE' AND application_status='NOT_STARTED' "
   "AND application_method='ONE_CLICK' ORDER BY match_score DESC LIMIT 1").fetchone()
c.close()
print("reloading just-applied job:", row[3], row[2])
d=nk.build_driver(headless=False)
assert nk.login(d, os.getenv("NAUKRI_EMAIL",""), os.getenv("NAUKRI_PASSWORD",""))
d.get(row[2]); time.sleep(4)
btns=[b.text.strip() for b in d.find_elements(By.XPATH,"//button") if b.text.strip()][:12]
print("buttons:", btns)
body=d.find_element(By.TAG_NAME,"body").text.lower()
print("'applied' in body:", "applied" in body)
import re
for kw in ["applied on","you have applied","already applied","application"]:
    if kw in body:
        i=body.find(kw); print(f"  ctx[{kw}]:", body[max(0,i-30):i+40].replace('\n',' '))
print("badge_present():", nk._applied_badge_present(d))
d.quit()
