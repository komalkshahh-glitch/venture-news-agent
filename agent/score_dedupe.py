"""Phase 5: score every story and remove repeats.

Score = source weight x relevance confidence (0-1) x news-type boost.

Repeats are removed three ways:
  1. same link (after cleaning tracking bits from it)
  2. near-identical headline (85%+ similar)
  3. same event from different outlets (e.g. the same funding round) -> merged
     into ONE line with all the links, highest-weight source first
And against past weeks, using the History tab.
"""
from __future__ import annotations

import json
import re


from agent.config import cfg
from agent.matching import normalize_headline, same_headline

MONEY_TYPES = {"funding", "new investor", "valuation", "acquisition"}
STOPWORDS = {"a", "an", "the", "of", "by", "for", "to", "in", "on", "and", "with", "new", "its", "at"}


def weight(source_type: str) -> float:
    return float(cfg()["source_weights"].get(source_type, cfg()["source_weights"]["other"]))


def score(c: dict) -> float:
    boost = cfg()["news_type_boost"]
    return round(weight(c["source_type"]) * float(c.get("relevance") or 0)
                 * float(boost.get(c.get("news_type") or "other", boost["other"])), 3)


def details(c: dict) -> dict:
    d = c.get("details")
    if d is None:
        try:
            d = json.loads(c.get("details_json") or "{}")
        except json.JSONDecodeError:
            d = {}
        c["details"] = d
    return d


def _amount_key(s: str) -> str:
    """'$2 million' and '$2M' -> '2m'"""
    s = (s or "").lower().replace(",", "").replace(" ", "")
    m = re.search(r"(\d+(?:\.\d+)?)(k|m|mn|million|b|bn|billion)?", s)
    if not m:
        return ""
    unit = {"mn": "m", "million": "m", "bn": "b", "billion": "b"}.get(m.group(2) or "", m.group(2) or "")
    return f"{float(m.group(1)):g}{unit}"


def same_event(a: dict, b: dict) -> bool:
    """Two articles about the same venture describe the same thing."""
    if a["venture_name"].lower() != b["venture_name"].lower():
        return False
    if (a["source_type"] == "sec_filing") != (b["source_type"] == "sec_filing"):
        return False  # SEC filings get their own line, as in the spec's example digest
    if a.get("clean_url") and a["clean_url"] == b.get("clean_url") and "news.google.com" not in a["clean_url"]:
        return True
    if same_headline(a["headline"], b["headline"]):
        return True
    da, db = details(a), details(b)
    ta, tb = a.get("news_type"), b.get("news_type")
    if ta in MONEY_TYPES and tb in MONEY_TYPES:
        amt_a, amt_b = _amount_key(da.get("funding_amount", "")), _amount_key(db.get("funding_amount", ""))
        if amt_a and amt_a == amt_b:
            return True
        ra, rb = (da.get("round") or "").lower(), (db.get("round") or "").lower()
        if ra and ra == rb and not (amt_a and amt_b):
            return True
    if ta == tb:
        # Strict: every meaningful word of the shorter event summary must appear in
        # the longer one, and it needs at least 4 such words. So "$2M seed round led
        # by X" matches "$2M seed round led by X LLC", but "hires new CTO" never
        # matches "hires new CFO", and "wins pitch competition" is too vague to merge.
        wa = set(normalize_headline(da.get("event_summary", "")).split()) - STOPWORDS
        wb = set(normalize_headline(db.get("event_summary", "")).split()) - STOPWORDS
        small, big = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
        if len(small) >= 4 and small <= big:
            return True
    return False


def already_posted(c: dict, history: list[dict]) -> tuple[bool, bool]:
    """(skip, is_update). Skip if this link/headline/event was posted before;
    is_update if it is a known event with genuinely new detail."""
    venture = c["venture_name"].lower()
    for h in history:
        if c.get("clean_url") and c["clean_url"] == h.get("clean_url"):
            return True, False
        if h.get("venture_name", "").lower() == venture and same_headline(c["headline"], h.get("headline", "")):
            return True, False
    d = details(c)
    if d.get("past_event_match"):
        return (False, True) if d.get("new_detail_vs_past") else (True, False)
    for h in history:  # rule-based backup for the same funding round in a later week
        if h.get("venture_name", "").lower() != venture:
            continue
        try:
            hd = json.loads(h.get("details_json") or "{}")
        except json.JSONDecodeError:
            hd = {}
        if c.get("news_type") in MONEY_TYPES and h.get("news_type") in MONEY_TYPES:
            ak = _amount_key(d.get("funding_amount", ""))
            if ak and ak == _amount_key(hd.get("funding_amount", "")):
                new_investors = set(map(str.lower, d.get("investors") or [])) - \
                    set(map(str.lower, hd.get("investors") or []))
                return (False, True) if new_investors else (True, False)
    return False, False


def _richness(c: dict) -> int:
    d = details(c)
    return sum(bool(d.get(k)) for k in ("funding_amount", "round", "investors", "valuation",
                                        "other_key_numbers", "northeastern_connection"))


def group_events(items: list[dict]) -> list[dict]:
    """Merge same-event articles. Returns events:
    {venture_name, items (best first), score, is_update, northeastern}"""
    items = sorted(items, key=score, reverse=True)
    events: list[dict] = []
    for c in items:
        home = next((e for e in events if any(same_event(c, x) for x in e["items"])), None)
        if home:
            if not any(c.get("clean_url") == x.get("clean_url") and c.get("clean_url") for x in home["items"]):
                home["items"].append(c)
        else:
            events.append({"venture_name": c["venture_name"], "items": [c]})
    for e in events:
        e["items"].sort(key=lambda x: (weight(x["source_type"]), score(x)), reverse=True)
        e["score"] = max(score(x) for x in e["items"])
        e["is_update"] = any(x.get("_is_update") for x in e["items"])
        e["northeastern"] = any(x["source_type"] == "northeastern" for x in e["items"])
        # Use the TL;DR Claude wrote from the most detailed article (names investors,
        # amounts, numbers), then the highest-weight source
        best = max(e["items"], key=lambda x: (x.get("extracted_by") == "claude", _richness(x),
                                              weight(x["source_type"]), score(x)))
        e["tldr"] = details(best).get("one_line_tldr") or best["headline"]
    return events


def order_by_venture(events: list[dict]) -> list[tuple[str, list[dict]]]:
    by_v: dict[str, list[dict]] = {}
    for e in events:
        by_v.setdefault(e["venture_name"], []).append(e)
    out = [(name, sorted(evs, key=lambda e: e["score"], reverse=True)) for name, evs in by_v.items()]
    return sorted(out, key=lambda kv: kv[1][0]["score"], reverse=True)


def dedupe_for_digest(ready: list[dict], history: list[dict]) -> tuple[list[dict], dict]:
    counts = {"ready": len(ready), "already_posted": 0, "updates": 0}
    fresh = []
    for c in ready:
        skip, is_update = already_posted(c, history)
        if skip:
            counts["already_posted"] += 1
            continue
        c["_is_update"] = is_update
        counts["updates"] += int(is_update)
        fresh.append(c)
    events = group_events(fresh)
    counts["merged"] = len(fresh) - len(events)
    return events, counts


def headline_key(c: dict) -> str:
    return normalize_headline(c["headline"])
