"""Entry point kept for `uvicorn server:app`. The application lives in app/ (see app/main.py)."""
import logging

from app.main import create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")

app = create_app()
