"""Serve the built hash-router SPA from the internal application only."""
import os
from pathlib import Path
from fastapi.staticfiles import StaticFiles


def install_frontend(app):
    default = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    directory = Path(os.environ.get("VETAI_STATIC_DIR", str(default)))
    if (directory / "index.html").is_file():
        # Must be installed AFTER all API routes. StaticFiles prevents traversal.
        app.mount("/", StaticFiles(directory=str(directory), html=True), name="frontend")
