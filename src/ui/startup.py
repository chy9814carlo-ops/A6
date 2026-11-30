"""Standalone entry-point — run the portal without uvicorn CLI tricks."""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure the package parent is on sys.path so "ui.app" resolves.
_HERE = Path(__file__).resolve().parent  # .../src/ui/
sys.path.insert(0, str(_HERE.parent))    # .../src/ → top of sys.path

import uvicorn

from ui.config import UI_HOST, UI_PORT


def main() -> None:
    """Launch the A6 portal.  Call via `python -m ui.start`."""
    print(f"Starting A6(ollama) upload portal on http://{UI_HOST}:{UI_PORT}/")
    uvicorn.run(
        "ui.app:app",
        host=UI_HOST,
        port=UI_PORT,
        log_level="info",
    )


if __name__ == "__main__":
    main()
