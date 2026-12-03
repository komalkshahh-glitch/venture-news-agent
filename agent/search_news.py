"""Phase 2: find news.

Three ways, all free:
  1. Site feeds (Northeastern Global News, The Huntington News, and other news
     sites' public feeds). Each feed is read ONCE per run and every venture is
     checked against it on this computer, so 500+ ventures cost a few requests.
  2. Google News search feed, one search per venture per week.
  3. Tavily web search (needs a free key), a quarter of the ventures each week.

Only news from the past `lookback_days` (7) is kept, from every source.
"""
from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from email.utils import parsedate_to_datetime

import feedparser

from agent.config import cfg, env
from agent.matching import (STARTUP_WORDS, clean_url, founder_found, item_id, name_mentioned,
                            relevance, source_type, venture_names)
from agent.polite_http import PoliteClient

FUNDING_WORDS = re.compile(r"\b(rais\w+|funding|seed|series [a-e]|invest\w*|acquir\w+|valuation|"
                           r"\$\s?\d[\d.,]*\s?(k|m|mn|million|b|billion)?|grant|award\w*|"
                           r"partner\w*|deal)\b", re.I)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_et_text() -> str:
    return datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M")


def cutoff_date() -> str:
    """Oldest publish date (YYYY-MM-DD) still counted as this week's news."""
    return (now_utc() - timedelta(days=int(cfg()["run"]["lookback_days"]) + 1)).strftime("%Y-%m-%d")


def to_ymd(s: str) -> str:
    """Any common date format -> 'YYYY-MM-DD' ('' if it can't be read)."""
    s = (s or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s[:10]
    try:
        return parsedate_to_datetime(s).strftime("%Y-%m-%d")
    except (TypeError, ValueError, IndexError):
        return ""


def strip_html(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return " ".join(html.unescape(s).split())


def candidate(v: dict, *, stype: str, source_name: str, headline: str, url: str,
              published: str, snippet: str, rel: dict, text: str = "") -> dict:
    return {
        "id": item_id(v["venture_name"], url, headline),
        "found_at": now_et_text(),  # Eastern time, like the Run Log
        "venture_name": v["venture_name"],
        "source_type": stype,
        "source_name": source_name,
        "headline": headline.strip(),
        "url": url,
        "clean_url": clean_url(url),
        "published": published,
        "snippet": snippet[:600],
        "match_level": rel["level"],
        "match_why": rel["why"],
        "status": "new",
        "_text": text,  # full article text, kept in memory only for extraction
    }


# ---------- 1. site feeds ----------

def _wordpress_posts(client: PoliteClient, site: str, since: datetime) -> list[dict]:
    """WordPress sites (news.northeastern.edu, huntnewsnu.com) list their posts,
    with full text, in one request."""
    posts, page = [], 1
    while page <= 5:
        r = client.get(f"https://{site}/wp-json/wp/v2/posts", params={
            "after": since.strftime("%Y-%m-%dT%H:%M:%S"), "per_page": 100, "page": page,
            "_fields": "date,link,title,excerpt,content"}, check_robots=True)
        if r is None or r.status_code != 200:
            break
        batch = r.json()
        posts += batch
        if len(batch) < 100:
            break
        page += 1
    return [{"headline": strip_html(p["title"]["rendered"]), "url": p["link"],
             "published": p["date"][:10], "snippet": strip_html(p.get("excerpt", {}).get("rendered", "")),
             "text": strip_html(p.get("content", {}).get("rendered", ""))} for p in posts]


def _rss_posts(client: PoliteClient, feed_url: str, since: datetime) -> list[dict]:
    r = client.get(feed_url, check_robots=True)
    if r is None or r.status_code != 200:
        return []
    out = []
    for e in feedparser.parse(r.text).entries:
        when = e.get("published_parsed") or e.get("updated_parsed")
        if when and datetime(*when[:6], tzinfo=timezone.utc) < since:
            continue
        body = " ".join(c.get("value", "") for c in e.get("content", [])) or e.get("summary", "")
        out.append({"headline": strip_html(e.get("title", "")), "url": e.get("link", ""),
                    "published": datetime(*when[:3]).strftime("%Y-%m-%d") if when else "",
                    "snippet": strip_html(e.get("summary", ""))[:600], "text": strip_html(body)})
    return out


def site_feeds(client: PoliteClient, ventures: list[dict], stats: dict) -> list[dict]:
    """Read every configured feed once, then check all ventures against each post."""
    since = now_utc() - timedelta(days=int(cfg()["run"]["lookback_days"]))
    feeds = cfg().get("feeds", {})
    posts = []
    for site in feeds.get("wordpress_sites", []) or []:
        try:
            got = _wordpress_posts(client, site, since)
            posts += [(p, site) for p in got]
        except Exception as e:  # one bad feed must not stop the run
            stats["errors"].append(f"feed {site}: {type(e).__name__}")
    for feed in feeds.get("rss", []) or []:
        try:
            posts += [(p, feed["name"]) for p in _rss_posts(client, feed["url"], since)]
        except Exception as e:
            stats["errors"].append(f"feed {feed.get('name')}: {type(e).__name__}")
    stats["feed_posts"] = len(posts)

    found = []
    for p, site_name in posts:
        stype = source_type(p["url"])
        if stype == "blocked":
            continue
        full = f"{p['headline']}\n{p['snippet']}\n{p['text']}"
        for v in ventures:
            rel = relevance(v, full, source=stype)
            if rel["level"] == "none":
                continue
            found.append(candidate(v, stype=stype, source_name=_source_label(p["url"], site_name),
                                   headline=p["headline"], url=p["url"], published=p["published"],
                                   snippet=p["snippet"], rel=rel, text=p["text"]))
    return found


def _source_label(url: str, fallback: str) -> str:
    labels = cfg().get("source_names", {}) or {}
    host = re.sub(r"^www\.", "", re.sub(r"^https?://", "", url).split("/")[0].lower())
    for dom, label in labels.items():
        if host == dom or host.endswith("." + dom):
            return label
    return fallback


# ---------- 2. Google News ----------

def google_news_query(v: dict) -> str:
    names = [f'"{n}"' for n in venture_names(v)]
    name_part = names[0] if len(names) == 1 else "(" + " OR ".join(names) + ")"
    context = [f'"{f}"' for f in v.get("founders", []) if len(f.split()) >= 2][:4]
    context.append('"Northeastern"')  # quoted, or Google also matches "Northeast"
    days = int(cfg()["run"]["lookback_days"])
    return f'{name_part} ({" OR ".join(context)}) when:{days}d'


def google_news(client: PoliteClient, v: dict) -> list[dict]:
    days = int(cfg()["run"]["lookback_days"])
    query = f'{v["_query"]} when:{days}d' if v.get("_query") else google_news_query(v)
    r = client.get("https://news.google.com/rss/search", params={
        "q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    if r is None or r.status_code != 200:
        raise RuntimeError(f"Google News HTTP {getattr(r, 'status_code', 'error')}")
    since = now_utc() - timedelta(days=int(cfg()["run"]["lookback_days"]) + 1)
    out = []
    for e in feedparser.parse(r.text).entries:
        try:
            when = parsedate_to_datetime(e.get("published", ""))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            when = None
        if when and when < since:
            continue
        src = e.get("source", {}) or {}
        publisher_url = src.get("href", "")
        stype = source_type(publisher_url or e.link, publisher_url)
        pub = (src.get("title") or "").strip()
        if stype == "other":
            for group in ("northeastern", "boston_startup_finance", "national_business"):
                if pub in ((cfg()["sources"].get(group) or {}).get("publisher_names") or []):
                    stype = group
        if stype == "blocked":
            continue
        title = e.get("title", "")
        if pub and title.endswith(" - " + pub):
            title = title[: -len(" - " + pub)]  # drop the " - Publisher Name" ending
        else:
            title = re.sub(r"\s-\s[^-]{2,80}$", "", title)
        title = title.strip()
        if any(name_mentioned(title, n, headline=True) for n in venture_names(v)):
            rel = relevance(v, title, source=stype, search_confirmed=True, headline=True)
        elif founder_found(title, v.get("founders", [])):
            # Founder in the headline; Google matched the venture name in the article body
            rel = {"level": "search_confirmed", "why": "founder in headline, venture in article"}
        else:
            continue  # venture only somewhere in the body of an unrelated-looking story
        if len(out) >= 20:
            break
        out.append(candidate(v, stype=stype, source_name=src.get("title", "Google News"),
                             headline=title, url=e.link,
                             published=when.strftime("%Y-%m-%d") if when else "",
                             snippet="", rel=rel))
    return out


# ---------- 3. Tavily web search ----------

def tavily(client: PoliteClient, v: dict) -> list[dict]:
    key = env("TAVILY_API_KEY")
    if not key:
        return []
    founder = next((f for f in v.get("founders", []) if len(f.split()) >= 2), "")
    query = f'"{venture_names(v)[0]}" {founder} startup'.strip()
    r = client.post_json("https://api.tavily.com/search", {
        # "news" returns dated news stories; "general" also returns profile pages
        # (LinkedIn, encyclopedias) that are not news.
        "query": query, "topic": "news", "search_depth": "basic", "max_results": 10,
        "time_range": "week"}, headers={"Authorization": f"Bearer {key}"})
    if r is None or r.status_code != 200:
        raise RuntimeError(f"Tavily HTTP {getattr(r, 'status_code', 'error')}")
    out = []
    for res in r.json().get("results", []):
        url = res.get("url", "")
        stype = source_type(url)
        if stype == "blocked" or not url:
            continue
        published = to_ymd(res.get("published_date") or "")
        if published and published < cutoff_date():
            continue  # older than this week
        text = f"{res.get('title', '')}\n{res.get('content', '')}"
        rel = relevance(v, text, source=stype)
        if rel["level"] == "none":
            continue
        out.append(candidate(v, stype=stype, source_name=_source_label(url, _host(url)),
                             headline=res.get("title", ""), url=url,
                             published=published,
                             snippet=res.get("content", ""), rel=rel))
    return out


def _host(url: str) -> str:
    return re.sub(r"^www\.", "", re.sub(r"^https?://", "", url).split("/")[0])


def needs_full_text(c: dict) -> bool:
    """Spec: fetch major-press and Northeastern articles; for everything else,
    only fetch if the snippet mentions funding or a deal."""
    if c.get("_text") or "news.google.com" in c["url"] or c["source_type"] == "sec_filing":
        return False
    if c["source_type"] in ("northeastern", "boston_startup_finance", "national_business"):
        return True
    return bool(FUNDING_WORDS.search(f"{c['headline']} {c['snippet']}"))


def fetch_text(client: PoliteClient, url: str) -> str:
    import trafilatura

    r = client.get(url, check_robots=True)
    if r is None or r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
        return ""
    return trafilatura.extract(r.text, include_comments=False, include_tables=False) or ""


def recheck_with_text(c: dict, v: dict) -> dict:
    """After reading the full article, re-run the relevance check on all of it."""
    text = f"{c['headline']}\n{c['snippet']}\n{c.get('_text', '')}"
    rel = relevance(v, text, source=c["source_type"],
                    search_confirmed=c["match_level"] == "search_confirmed")
    order = ["none", "weak", "search_confirmed", "northeastern", "strong"]
    if order.index(rel["level"]) > order.index(c["match_level"]):
        c["match_level"], c["match_why"] = rel["level"], rel["why"]
    return c


def looks_like_startup_news(c: dict) -> bool:
    return bool(STARTUP_WORDS.search(f"{c['headline']} {c['snippet']} {c.get('_text', '')[:3000]}"))
