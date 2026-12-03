"""Phase 1: read the ventures spreadsheet and clean it up.

The Excel/CSV file is only used to fill the Google Sheet the first time (and
to add new ventures later). After that, the "Ventures" tab in Google Sheets is
the source of truth.

Run on its own to preview the cleaned list:
    .venv/bin/python -m agent.load_ventures
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent

# How Komal's columns map to what the agent needs (confirmed Dec 3).
COLUMN_MAP = {
    "venture_name": ["Startup Name", "venture_name"],
    "primary_founder": ["Primary Founder"],
    "founders": ["All Founder(s)", "founder_names"],
    "website": ["WebsiteUrl", "website"],
    "website_alt": ["Startup Url"],
    "industry": ["Startup Industry"],
    "description": ["Startup Description"],
    "country": ["Project Country"],
    "linkedin": ["LinkedInUrl"],
    "aliases": ["aliases"],
}

# Same name, but really different ventures (confirmed with Komal), kept apart and
# labelled with the founder, e.g. "Name (Founder)". Stored as fingerprints so the
# public code does not list venture names. Add one with:
#   python -c "import hashlib;print(hashlib.sha256(b'name in lowercase').hexdigest()[:16])"
KEEP_SEPARATE = {"a94ac023f52d24c0"}

# Endings we drop to make an extra search name, e.g. "Quorvane AI" -> "Quorvane"
LEGAL_SUFFIX = re.compile(r"[\s,]+(inc\.?|llc|l\.l\.c\.|co\.|corp\.?|corporation|ltd\.?)$", re.I)
AI_SUFFIX = re.compile(r"[\s,]+(ai|\.ai)$", re.I)

VENTURE_COLUMNS = ["venture_name", "founders", "website", "aliases", "industry",
                   "description", "country", "linkedin", "active"]


def _pick(row: pd.Series, key: str) -> str:
    for col in COLUMN_MAP[key]:
        if col in row.index:
            val = row[col]
            if pd.notna(val) and str(val).strip():
                return " ".join(str(val).split())
    return ""


def split_names(text: str) -> list[str]:
    parts = re.split(r"[;,]|\s+and\s+|\s*&\s*", text or "")
    out = []
    for p in parts:
        p = re.sub(r"^(dr\.?|mr\.?|ms\.?|mrs\.?)\s+", "", p.strip(), flags=re.I)
        p = re.sub(r"\s+(md|phd|mba|jr\.?|sr\.?)$", "", p, flags=re.I).strip()
        if p:
            out.append(p)
    return out


def dedupe_people(names: list[str]) -> list[str]:
    """Drop repeats, including the same name in a different order ("K R Arjun" / "Arjun K R")."""
    seen, out = set(), []
    for n in names:
        key = tuple(sorted(n.lower().replace(".", "").split()))
        if key and key not in seen:
            seen.add(key)
            out.append(n)
    return out


def clean_website(url: str) -> str:
    url = url.strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    return url


def make_aliases(name: str, given: str) -> list[str]:
    aliases = split_names(given) if given else []
    from agent.matching import _distinctive

    # "Tavelo, Inc." -> "Tavelo" is always safe.
    short = LEGAL_SUFFIX.sub("", name).strip()
    # Dropping "AI" is only safe if what is left is not an ordinary word:
    # "Quorvane AI" -> no alias, since "Quorvane" alone could be anything, but
    # "BrightPath AI" -> "BrightPath".
    no_ai = AI_SUFFIX.sub("", short).strip()
    if no_ai != short and _distinctive(no_ai):
        short = no_ai
    if short and short.lower() != name.lower() and len(short) >= 4:
        aliases.append(short)
    return dedupe_people(aliases)


def find_input_file() -> Path:
    files = sorted(ROOT.glob("*.xlsx")) + sorted(ROOT.glob("*.csv"))
    if not files:
        raise FileNotFoundError("No ventures file (.xlsx or .csv) in the project folder.")
    return files[0]


def load_ventures(path: Path | None = None) -> tuple[list[dict], dict]:
    """Returns (ventures, report). report counts what was skipped or merged."""
    path = path or find_input_file()
    df = pd.read_excel(path) if path.suffix == ".xlsx" else pd.read_csv(path)
    report = {"rows": len(df), "skipped_no_name": 0, "merged_rows": 0, "kept_separate": []}

    groups: dict[str, dict] = {}
    for _, row in df.iterrows():
        name = _pick(row, "venture_name")
        if not name:
            report["skipped_no_name"] += 1
            continue
        founders = dedupe_people(split_names(_pick(row, "primary_founder")) + split_names(_pick(row, "founders")))
        key = name.lower()
        if hashlib.sha256(key.encode()).hexdigest()[:16] in KEEP_SEPARATE:
            label = founders[0] if founders else str(len(groups))
            key = f"{key}|{label.lower()}"
            name = f"{name} ({label})"
            report["kept_separate"].append(name)

        rec = {
            "venture_name": name,
            "founders": founders,
            "website": clean_website(_pick(row, "website") or _pick(row, "website_alt")),
            "aliases": make_aliases(name, _pick(row, "aliases")),
            "industry": _pick(row, "industry"),
            "description": _pick(row, "description"),
            "country": _pick(row, "country"),
            "linkedin": _pick(row, "linkedin"),
            "active": "yes",
        }
        if key in groups:
            report["merged_rows"] += 1
            g = groups[key]
            g["founders"] = dedupe_people(g["founders"] + rec["founders"])
            g["aliases"] = dedupe_people(g["aliases"] + rec["aliases"])
            for f in ("website", "industry", "description", "country", "linkedin"):
                if not g[f]:
                    g[f] = rec[f]
                elif f == "description" and rec[f] and rec[f] not in g[f]:
                    g[f] = f"{g[f]} | {rec[f]}"
        else:
            groups[key] = rec

    ventures = list(groups.values())
    report["ventures"] = len(ventures)
    report["no_founder"] = sum(1 for v in ventures if not v["founders"])
    report["no_website"] = sum(1 for v in ventures if not v["website"])
    return ventures, report


def to_rows(ventures: list[dict]) -> list[list[str]]:
    """Flatten for Google Sheets: lists become '; '-separated text."""
    rows = [VENTURE_COLUMNS]
    for v in ventures:
        rows.append(["; ".join(v[c]) if isinstance(v[c], list) else v[c] for c in VENTURE_COLUMNS])
    return rows


def main() -> int:
    ventures, r = load_ventures()
    print(f"Read {r['rows']} rows -> {r['ventures']} ventures")
    print(f"  skipped (no name): {r['skipped_no_name']}")
    print(f"  duplicate rows merged: {r['merged_rows']}")
    print(f"  kept separate: {', '.join(r['kept_separate']) or 'none'}")
    print(f"  no founder listed: {r['no_founder']}   no website: {r['no_website']}\n")
    show = int(sys.argv[1]) if len(sys.argv) > 1 else 15
    for v in ventures[:show]:
        extra = f"  (also: {', '.join(v['aliases'])})" if v["aliases"] else ""
        print(f"- {v['venture_name']}{extra} | founders: {', '.join(v['founders']) or '-'}")
    if len(ventures) > show:
        print(f"... and {len(ventures) - show} more")
    return 0


if __name__ == "__main__":
    sys.exit(main())
