"""Configuration — loaded from ``.env`` or environment variables."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env next to this package (project root).
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(_ENV_FILE, override=True)

BASE_URL: str = os.environ.get("DIFY_BASE_URL", "http://localhost/v1")
API_KEY: str = os.environ.get("DIFY_API_KEY", "").strip()
if not API_KEY:
    raise RuntimeError(
        "DIFY_API_KEY is not set. Put it in A6/UI/.env (gitignored) or the environment — never commit it."
    )
DIFY_USER: str = os.environ.get("DIFY_USER", "a6-portal")
TIMEOUT_SEC: int = int(os.environ.get("DIFY_TIMEOUT", "3600"))
UI_HOST: str = os.environ.get("UI_HOST", "127.0.0.1")
UI_PORT: int = int(os.environ.get("UI_PORT", "8000"))
MAX_FILE_SIZE_MB: int = int(os.environ.get("MAX_FILE_SIZE_MB", "15"))
SOFFICE_PATH: str = os.environ.get(
    "SOFFICE_PATH",
    r"C:\Program Files\LibreOffice\program\soffice.com",
)

RUNS_DIR = Path(__file__).resolve().parent.parent.parent / "runs"
