"""Loads config.yaml and the secrets in .env (or GitHub Secrets)."""
from __future__ import annotations

import os
import warnings
from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv

warnings.filterwarnings("ignore", message="SOCKS support")  # harmless library notice

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# On GitHub the logs of a public repo are public, so we never print venture
# names or article titles there, only counts.
IN_CI = os.getenv("GITHUB_ACTIONS") == "true"


@lru_cache(maxsize=1)
def cfg() -> dict:
    with open(ROOT / "config.yaml") as f:
        return yaml.safe_load(f)


def env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def say(msg: str, private: str = "") -> None:
    """Print a progress line. `private` details (names, titles) are only shown locally."""
    if private and not IN_CI:
        print(f"{msg} {private}", flush=True)
    else:
        print(msg, flush=True)
