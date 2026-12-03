"""Phase 4: Claude reads each article and pulls out the facts.

This uses Claude Code (the same Claude Komal uses, signed in with her
Northeastern account) instead of the pay-per-use Anthropic API. On GitHub it
signs in with the CLAUDE_CODE_OAUTH_TOKEN secret.

If Claude is not available for some reason, a simple rule-based fallback fills
in what it can (the digest still goes out, just with plainer summaries).
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from agent.config import cfg, env

NEWS_TYPES = ["funding", "new investor", "valuation", "acquisition", "partnership",
              "product launch", "award", "hiring or leadership change", "pitch competition", "other"]

FIELDS_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "relevance_confidence": {"type": "number"},
            "news_type": {"type": "string", "enum": NEWS_TYPES},
            "funding_amount": {"type": "string"},
            "round": {"type": "string"},
            "investors": {"type": "array", "items": {"type": "string"}},
            "valuation": {"type": "string"},
            "other_key_numbers": {"type": "string"},
            "founders_mentioned": {"type": "array", "items": {"type": "string"}},
            "northeastern_connection": {"type": "string"},
            "other_names_mentioned": {"type": "array", "items": {"type": "string"}},
            "one_line_tldr": {"type": "string"},
            "event_summary": {"type": "string"},
            "same_as_past_event": {"type": ["integer", "null"]},
            "new_detail_vs_past": {"type": "string"},
            "follow_up_queries": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["id", "relevance_confidence", "news_type", "one_line_tldr"],
    }}},
    "required": ["items"],
}

INSTRUCTIONS = """You extract facts from news about early-stage startups ("ventures") connected to
Northeastern University, for a weekly marketing digest. For EACH item below, return one result.

Rules:
- Only use what the text says. Leave a field as "" or [] if it is not stated. Never guess.
- relevance_confidence (0 to 1): how sure you are the item is really about THIS venture (use the
  venture description, founders and website to judge). Many venture names are common words; if the
  item is about a different company, person or thing with the same name, give 0.1 or less. If you
  only have a headline and cannot tell, give 0.4 to 0.6.
- news_type: one of: {types}.
- funding_amount like "$2M"; round like "seed" or "Series A"; investors = lead and participating.
- valuation only if stated. other_key_numbers: revenue, users, customers, employees, if stated.
- northeastern_connection: e.g. "alumni", "IDEA", "Sherman Center", "student founders" — only if stated.
- other_names_mentioned: other people, programs or companies named (Northeastern articles only).
- one_line_tldr: plain language, 25 words max, no hype words (no "exciting", "groundbreaking",
  "revolutionary"). Do not start with the venture name; the digest already shows it.
  For SEC filings say it came from an SEC filing.
- event_summary: 3 to 8 words naming the underlying event, e.g. "$2M seed round led by X".
- same_as_past_event: if the item is about the same event as one of the venture's PAST POSTED
  EVENTS (listed with numbers), give that number, otherwise null.
- new_detail_vs_past: if same_as_past_event is set and the item adds genuinely new facts (for
  example the investor list is now announced), describe the new fact in a few words; else "".
- follow_up_queries: only for Northeastern sources: 0 to 2 short news search phrases about any NEW
  funding or partner the article mentions (e.g. "\\"Acme Robotics\\" \\"Example Ventures\\"").
Return JSON only, shaped as {{"items": [...]}}, one entry per item id.
"""


def past_events(history_by_venture: dict, venture: str, n: int = 5) -> list[dict]:
    """The venture's last n posted events (one History row per link, so merge by event)."""
    seen, out = set(), []
    for h in reversed(history_by_venture.get(venture.lower(), [])):
        key = h.get("event_key") or h.get("tldr")
        if key not in seen:
            seen.add(key)
            out.append(h)
        if len(out) == n:
            break
    return list(reversed(out))


def find_claude() -> str | None:
    for candidate in [env("CLAUDE_BIN"), shutil.which("claude") or ""]:
        if candidate and os.path.exists(candidate):
            return candidate
    # Claude desktop app on a Mac bundles Claude Code here
    mac = sorted(glob.glob(os.path.expanduser(
        "~/Library/Application Support/Claude/claude-code/*/*/claude.app/Contents/MacOS/claude")))
    return mac[-1] if mac else None


def _item_payload(c: dict, v: dict, past: list[dict]) -> dict:
    text = c.get("_text") or ""
    limit = 9000 if c["source_type"] == "northeastern" else 5000
    return {
        "id": c["id"],
        "venture": {"name": c["venture_name"], "description": v.get("description", "")[:400],
                    "industry": v.get("industry", ""), "founders": v.get("founders", []),
                    "website": v.get("website", "")},
        "source": c["source_name"], "source_type": c["source_type"],
        "headline": c["headline"], "published": c["published"],
        "snippet": c.get("snippet", "")[:800],
        "full_text": text[:limit] if text else "(not available - judge from headline/snippet)",
        "sec_filing_fields": c.get("_sec"),
        "past_posted_events": [{"number": i, "date": p.get("posted_at", "")[:10],
                                "tldr": p.get("tldr", "")} for i, p in enumerate(past)],
    }


def _run_claude(binary: str, prompt: str) -> list[dict]:
    model = (cfg().get("claude", {}) or {}).get("model") or ""
    args = [binary, "-p", "--output-format", "json", "--tools", "", "--strict-mcp-config",
            "--no-session-persistence", "--json-schema", json.dumps(FIELDS_SCHEMA)]
    if model:
        args += ["--model", model]
    with tempfile.TemporaryDirectory() as tmp:  # empty folder: no project files for Claude to see
        proc = subprocess.run(args, input=prompt, capture_output=True, text=True,
                              timeout=240, cwd=tmp)
    if proc.returncode != 0:
        raise RuntimeError(f"Claude exited with code {proc.returncode}")
    outer = json.loads(proc.stdout)
    if outer.get("is_error"):
        raise RuntimeError("Claude returned an error")
    data = outer.get("structured_output")
    if data is None:
        text = outer.get("result", "")
        m = re.search(r"\{.*\}", text, re.S)
        data = json.loads(m.group(0)) if m else {}
    return data.get("items", [])


def extract(cands: list[dict], ventures_by_name: dict, history_by_venture: dict,
            stats: dict) -> None:
    """Adds c["details"] (and relevance, news_type, tldr) to each candidate, in place."""
    if not cands:
        return
    binary = find_claude() if not stats.get("claude_off") else None
    batch_size = int((cfg().get("claude", {}) or {}).get("batch_size", 6))
    for start in range(0, len(cands), batch_size):
        batch = cands[start:start + batch_size]
        results = {}
        if binary:
            payload = [_item_payload(c, ventures_by_name.get(c["venture_name"], {}),
                                     past_events(history_by_venture, c["venture_name"]))
                       for c in batch]
            prompt = INSTRUCTIONS.format(types=", ".join(NEWS_TYPES)) + "\nITEMS:\n" + \
                json.dumps(payload, ensure_ascii=False)
            for attempt in range(2):
                try:
                    results = {r["id"]: r for r in _run_claude(binary, prompt) if "id" in r}
                    stats["claude_calls"] = stats.get("claude_calls", 0) + 1
                    break
                except Exception as e:
                    if attempt == 1:
                        stats["errors"].append(f"Claude extraction failed: {type(e).__name__}")
                        # Don't let a broken sign-in or a slow Claude use up the whole run:
                        # use the rule-based summaries for everything else today.
                        stats["claude_off"] = True
                        binary = None
        for c in batch:
            r = results.get(c["id"])
            if r:
                c["details"] = r
                c["extracted_by"] = "claude"
            else:
                c["details"] = fallback_extract(c)
                c["extracted_by"] = "rules"
            d = c["details"]
            # Turn "same as past event #2" into that event's text, so it still makes sense later
            past = past_events(history_by_venture, c["venture_name"])
            idx = d.get("same_as_past_event")
            d["past_event_match"] = past[idx].get("tldr", "") if isinstance(idx, int) and 0 <= idx < len(past) else ""
            if c.get("_sec"):
                d.update({k: c["_sec"][k] for k in ("total_offering_amount", "total_amount_sold",
                                                    "date_of_first_sale", "filing_date")})
                d["news_type"] = d.get("news_type") or "funding"
                # SEC numbers come straight from the filing, so use the exact summary
                from agent.search_sec import form_d_tldr
                d["one_line_tldr"] = form_d_tldr(c["_sec"])
            c["news_type"] = d.get("news_type", "other")
            c["tldr"] = d.get("one_line_tldr", "")
            c["relevance"] = float(d.get("relevance_confidence", 0.5) or 0)


# ---------- fallback when Claude is not available ----------

AMOUNT = re.compile(r"\$\s?\d[\d.,]*\s?(?:k|m|mn|million|b|bn|billion)?\b", re.I)
ROUND = re.compile(r"\b(pre-seed|seed|series [a-e]|angel|bridge|grant)\b", re.I)
TYPE_HINTS = [
    ("acquisition", r"\b(acquir\w+|acquisition|bought by)\b"),
    ("funding", r"\b(rais\w+|funding|seed round|series [a-e]|closes \$)\b"),
    ("pitch competition", r"\b(pitch (competition|contest|night)|demo day)\b"),
    ("award", r"\b(award\w*|wins?|winner|prize|honou?r\w*)\b"),
    ("partnership", r"\b(partner\w*|collaborat\w+)\b"),
    ("product launch", r"\b(launch\w*|unveil\w*|introduc\w+|releases?)\b"),
    ("hiring or leadership change", r"\b(hires?|appoint\w*|names .* (ceo|cto|coo))\b"),
]


def fallback_extract(c: dict) -> dict:
    text = f"{c['headline']} {c.get('snippet', '')} {(c.get('_text') or '')[:4000]}"
    news_type = next((t for t, rx in TYPE_HINTS if re.search(rx, text, re.I)), "other")
    amt, rnd = AMOUNT.search(text), ROUND.search(text)
    conf = {"strong": 0.85, "northeastern": 0.55, "search_confirmed": 0.5, "weak": 0.3}.get(
        c["match_level"], 0.3)
    words = c["headline"].split()
    return {"id": c["id"], "relevance_confidence": conf, "news_type": news_type,
            "funding_amount": amt.group(0).replace(" ", "") if amt and news_type == "funding" else "",
            "round": rnd.group(0) if rnd and news_type == "funding" else "",
            "investors": [], "valuation": "", "other_key_numbers": "",
            "founders_mentioned": [], "northeastern_connection": "",
            "one_line_tldr": " ".join(words[:25]), "event_summary": " ".join(words[:8]),
            "same_as_past_event": None, "new_detail_vs_past": "", "follow_up_queries": []}
