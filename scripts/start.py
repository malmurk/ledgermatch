"""One command on a clean machine with Python 3.12 or newer.

    python scripts/start.py           the demo on http://127.0.0.1:4320, Ctrl+C stops it
    python scripts/start.py --test    the type check and all tests

The first call makes a virtual environment in .venv and installs what is needed there.
"""

from __future__ import annotations

import os
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).parent.parent
FOLDER = ROOT / ".venv"
PYTHON = FOLDER / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def run(*words: str) -> int:
    try:
        return subprocess.run([str(PYTHON), *words], cwd=ROOT, check=False).returncode
    except KeyboardInterrupt:
        return 0


def has(*modules: str) -> bool:
    words = [str(PYTHON), "-c", f"import {', '.join(modules)}"]
    return subprocess.run(words, cwd=ROOT, check=False, capture_output=True).returncode == 0


def main() -> int:
    if sys.version_info < (3, 12):
        print("Ledgermatch needs Python 3.12 or newer")
        return 1
    testing = "--test" in sys.argv[1:]
    if not PYTHON.exists():
        print("Making a virtual environment in .venv")
        venv.create(FOLDER, with_pip=True)
    needed = ("ledgermatch", "uvicorn", "fastapi", *(("pytest", "mypy") if testing else ()))
    if not has(*needed):
        print("Installing, about a minute")
        if run("-m", "pip", "install", "-q", "-e", ".[dev]" if testing else "."):
            return 1
    if not testing:
        return run("-m", "ledgermatch", "demo", *sys.argv[1:])
    run("-m", "playwright", "install", "chromium")
    return run("-m", "mypy") or run("-m", "pytest")


if __name__ == "__main__":
    raise SystemExit(main())
