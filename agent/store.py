"""The agent's database.

Normally this is the Google Sheet (tabs below). For testing on Komal's
computer without Google set up, `--local` uses JSON files in the data/ folder
instead (data/ is never uploaded).

Tabs:
  Ventures     - the list of ventures (source of truth; edit it in the browser)
  Candidates   - news found by the daily searches, waiting for Tuesday's digest
  History      - every story already posted to Slack (so nothing repeats)
  Needs Review - borderline results that were kept out of Slack
  Run Log      - one line per run: counts and errors
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from agent.config import ROOT, env
from agent.load_ventures import VENTURE_COLUMNS, load_ventures, to_rows

TABS = {
    "Ventures": VENTURE_COLUMNS,
    "Candidates": ["id", "found_at", "venture_name", "source_type", "source_name", "headline",
                   "url", "clean_url", "published", "snippet", "match_level", "match_why",
                   "status", "relevance", "news_type", "tldr", "extracted_by", "details_json"],
    "History": ["posted_at", "digest_week", "venture_name", "event_key", "headline", "clean_url",
                "source_name", "news_type", "tldr", "details_json"],
    "Needs Review": ["found_at", "venture_name", "headline", "url", "source_name", "reason"],
    "Run Log": ["run_at", "run_type", "ventures_searched", "results_found", "kept", "merged",
                "held_for_review", "web_requests", "errors", "notes"],
}


def _split_list(s: str) -> list[str]:
    return [x.strip() for x in str(s or "").split(";") if x.strip()]


def _clean_venture(r: dict) -> dict | None:
    if str(r.get("active", "yes")).strip().lower() in ("no", "n", "false", "0"):
        return None
    name = str(r.get("venture_name", "")).strip()
    if not name:
        return None
    v = {c: str(r.get(c, "") or "").strip() for c in VENTURE_COLUMNS}
    v["founders"] = _split_list(v["founders"])
    v["aliases"] = _split_list(v["aliases"])
    return v


def _row(record: dict, header: list[str]) -> list[str]:
    out = []
    for c in header:
        val = record.get(c, "")
        if isinstance(val, (list, dict)):
            val = json.dumps(val) if isinstance(val, dict) else "; ".join(val)
        val = "" if val is None else str(val)
        out.append(val[:45000])  # Google Sheets cell limit is 50,000 characters
    return out


class LocalStore:
    """JSON files in data/ — for testing on Komal's computer."""

    def __init__(self, folder: Path | None = None):
        self.folder = folder or ROOT / "data"
        self.folder.mkdir(exist_ok=True)

    def _path(self, tab: str) -> Path:
        return self.folder / (tab.lower().replace(" ", "_") + ".json")

    def _read(self, tab: str) -> list[dict]:
        p = self._path(tab)
        return json.loads(p.read_text()) if p.exists() else []

    def _write(self, tab: str, rows: list[dict]) -> None:
        self._path(tab).write_text(json.dumps(rows, indent=1))

    def get_ventures(self) -> list[dict]:
        rows = self._read("Ventures")
        if not rows:  # first time: fill from the spreadsheet in the folder
            ventures, _ = load_ventures()
            rows = [dict(zip(VENTURE_COLUMNS, r)) for r in to_rows(ventures)[1:]]
            self._write("Ventures", rows)
        return [v for v in (_clean_venture(r) for r in rows) if v]

    def get(self, tab: str) -> list[dict]:
        return self._read(tab)

    def append(self, tab: str, records: list[dict]) -> None:
        if records:
            header = TABS[tab]
            self._write(tab, self._read(tab) + [dict(zip(header, _row(r, header))) for r in records])

    def replace(self, tab: str, records: list[dict]) -> None:
        header = TABS[tab]
        self._write(tab, [dict(zip(header, _row(r, header))) for r in records])

    def link(self) -> str:
        return ""


class SheetStore:
    """The Google Sheet."""

    SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

    def __init__(self):
        import gspread
        from google.oauth2.service_account import Credentials

        raw = env("GOOGLE_SERVICE_ACCOUNT_JSON")  # on GitHub this comes from a Secret
        if raw:
            creds = Credentials.from_service_account_info(json.loads(raw), scopes=self.SCOPES)
        else:
            path = ROOT / env("GOOGLE_SERVICE_ACCOUNT_FILE", "google-service-account.json")
            if not path.exists():
                raise FileNotFoundError(f"Google key file not found: {path.name}")
            creds = Credentials.from_service_account_file(path, scopes=self.SCOPES)
        sheet_id = env("GOOGLE_SHEET_ID")
        if not sheet_id:
            raise ValueError("GOOGLE_SHEET_ID is empty")
        self.sh = gspread.authorize(creds).open_by_key(sheet_id)
        self._ensure_tabs()

    def _retry(self, fn, *a, **kw):
        """Google sometimes answers 'too busy'; wait and try again."""
        for attempt in range(4):
            try:
                return fn(*a, **kw)
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(15 * (attempt + 1))

    def _ensure_tabs(self) -> None:
        """Create missing tabs. Never moves existing data: if a tab already has a
        header row, missing columns are only added at the end, and all reading and
        writing goes by column name, so extra or re-ordered columns are fine."""
        self.headers: dict[str, list[str]] = {}
        existing = {ws.title: ws for ws in self.sh.worksheets()}
        for title, header in TABS.items():
            ws = existing.get(title)
            if ws is None:
                ws = self.sh.add_worksheet(title=title, rows=200, cols=len(header))
            current = [h.strip() for h in ws.row_values(1)]
            while current and not current[-1]:
                current.pop()
            if not current:
                final = header
            else:
                final = current + [c for c in header if c not in current]
            if final != current:
                if ws.col_count < len(final):
                    ws.add_cols(len(final) - ws.col_count)
                ws.update([final], "A1")
                ws.freeze(rows=1)
            self.headers[title] = final
        default = existing.get("Sheet1")
        if default and not any(default.get_all_values()):
            self.sh.del_worksheet(default)

    def _ws(self, tab: str):
        return self.sh.worksheet(tab)

    def get_ventures(self) -> list[dict]:
        return [v for v in (_clean_venture(r) for r in self.get("Ventures")) if v]

    def get(self, tab: str) -> list[dict]:
        # numericise_ignore=["all"]: keep every value as text exactly as stored
        # (otherwise an id like "1234e567" would come back as a number)
        return self._retry(lambda: self._ws(tab).get_all_records(
            expected_headers=TABS[tab], default_blank="", numericise_ignore=["all"]))

    def append(self, tab: str, records: list[dict]) -> None:
        if records:
            header = self.headers[tab]
            rows = [_row(r, header) for r in records]
            self._retry(lambda: self._ws(tab).append_rows(rows, value_input_option="RAW",
                                                          table_range="A1"))

    def replace(self, tab: str, records: list[dict]) -> None:
        """Rewrite a tab. Writes the new rows first, then blanks any old rows left
        below them, so a failure part-way never leaves the tab empty."""
        from gspread.utils import rowcol_to_a1

        header = self.headers[tab]
        rows = [header] + [_row(r, header) for r in records]
        ws = self._ws(tab)
        if ws.row_count < len(rows):
            self._retry(ws.add_rows, len(rows) - ws.row_count)
        self._retry(ws.update, rows, "A1", value_input_option="RAW")
        if ws.row_count > len(rows):
            last = rowcol_to_a1(ws.row_count, max(ws.col_count, len(header)))
            self._retry(ws.batch_clear, [f"A{len(rows) + 1}:{last}"])

    def link(self) -> str:
        return f"https://docs.google.com/spreadsheets/d/{self.sh.id}"


def open_store(local: bool = False):
    return LocalStore() if local else SheetStore()


def import_ventures(store) -> str:
    """Add ventures from the spreadsheet file that are not in the Ventures tab yet.
    Never changes or removes rows already in the tab."""
    ventures, report = load_ventures()
    have = {str(r.get("venture_name", "")).strip().lower() for r in store.get("Ventures")}
    new = [dict(zip(VENTURE_COLUMNS, r)) for r in to_rows(ventures)[1:]
           if r[0].strip().lower() not in have]
    store.append("Ventures", new)
    return (f"Ventures tab: {len(have)} already there, {len(new)} added "
            f"({report['ventures']} ventures in the file).")
