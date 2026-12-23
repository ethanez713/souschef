"""Vercel's entrypoint: it looks for a module at the repo root, and the package is in src/."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from souschef.web.app import app  # noqa: E402

__all__ = ["app"]
