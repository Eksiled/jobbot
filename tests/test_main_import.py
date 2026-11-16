"""Startup regression: `main.py` must import in a fresh interpreter (17.11 — circular import part_tg_outreach ↔ part_onboard
crashed the bot at start while the in-process test suite passed, because the suite imports modules in another order)."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_main_imports_in_fresh_interpreter():
    result = subprocess.run([sys.executable, "-c", "import main"], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
