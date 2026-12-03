"""Phase 0 checkpoint: confirms the project is set up correctly.

Run with:  .venv/bin/python -m agent.setup_check
"""
import importlib
import subprocess
import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", message="SOCKS support")  # harmless library notice

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ["feedparser", "httpx", "trafilatura", "rapidfuzz", "gspread",
            "google.auth", "dotenv", "yaml", "pandas", "openpyxl", "tenacity"]


def main() -> int:
    problems = []

    if sys.version_info < (3, 11):
        problems.append(f"Python is {sys.version.split()[0]}; need 3.11 or newer.")

    for name in PACKAGES:
        try:
            importlib.import_module(name)
        except ImportError:
            problems.append(f"Missing library: {name}")

    try:
        subprocess.run(["git", "--version"], check=True, capture_output=True)
    except Exception:
        problems.append("Git is not installed.")

    for f in [".env", ".gitignore", "config.yaml", "requirements.txt"]:
        if not (ROOT / f).exists():
            problems.append(f"Missing file: {f}")

    ignored = (ROOT / ".gitignore").read_text() if (ROOT / ".gitignore").exists() else ""
    if ".env" not in ignored.split():
        problems.append(".env is not in .gitignore (keys could be uploaded).")

    if not list(ROOT.glob("*.xlsx")) + list(ROOT.glob("*.csv")):
        problems.append("No ventures file (.xlsx or .csv) found in the project folder.")

    if problems:
        print("Setup has problems:")
        for p in problems:
            print("  -", p)
        return 1
    print("Setup OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
