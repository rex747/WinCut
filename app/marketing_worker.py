import os, time, logging
from dotenv import load_dotenv
from pathlib import Path
load_dotenv(Path(__file__).resolve().parent.parent / ".env")
from .services.marketing_agent import process_cycle

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
if __name__ == "__main__":
    interval = max(60, int(os.getenv("MARKETING_INTERVAL_MINUTES", "60")) * 60)
    while True:
        try:
            logging.info("Marketing cycle: %s", process_cycle())
        except Exception:
            logging.exception("Marketing cycle failed")
        time.sleep(interval)
