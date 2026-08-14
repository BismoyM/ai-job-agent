"""Bulk Naukri apply — target 20 applications at >=50% match."""
import logging
import os
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / "config" / ".env")
from scrapers import naukri_scraper
from db import store

LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "nk_bulk.log"),
        logging.StreamHandler(),
    ],
)

store.init_db()
email = os.getenv("NAUKRI_EMAIL")
password = os.getenv("NAUKRI_PASSWORD")
cv = os.path.expanduser("~/Downloads/Bismoy_MaharanaSDET.pdf")
min_score = float(os.getenv("MIN_APPLY_SCORE", "50"))

print(f"▶ Naukri bulk apply: target 20, min_score={min_score}")
found, applied, errors = naukri_scraper.run(
    email, password, cv,
    max_apply=20, min_score=min_score, headless=False,
    daily_portal_max=30, daily_total_max=60,
)
print(f"\n{'='*50}\nNAUKRI: found={found} applied={applied} errors={errors}\n{'='*50}")
