"""Vercel entrypoint. The logic lives in webapp.py at the repository root."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp import make_app  # noqa: E402

app = make_app()
