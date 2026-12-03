"""Small helpers for matching: clean links, compare headlines, find venture
names in text, and decide what kind of source a link is."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from rapidfuzz import fuzz

from agent.config import cfg

TRACKING_PARAMS = re.compile(r"^(utm_.*|ref|ref_src|ref_url|fbclid|gclid|mc_cid|mc_eid|cmpid|"
                             r"src|source|ncid|guccounter|_hsenc|_hsmi|mkt_tok|oc|smid|sr_share)$", re.I)

STARTUP_WORDS = re.compile(r"\b(startup|start-up|founder|co-founder|raises?|raised|funding|seed|"
                           r"series [a-d]|investors?|venture|launch(es|ed)?|company|pitch|"
                           r"accelerator|entrepreneur\w*|acquir\w*|valuation)\b", re.I)

NORTHEASTERN_WORDS = re.compile(r"\b(northeastern|IDEA venture|IDEA accelerator|Husky Startup|"
                                r"Sherman Center|Mosaic)\b", re.I)


# ---------- links ----------

def clean_url(url: str) -> str:
    """Same article = same cleaned link. Drops tracking bits, www, and trailing slashes."""
    if not url:
        return ""
    parts = urlsplit(url.strip())
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("m.") and host.count(".") >= 2:
        host = host[2:]
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not TRACKING_PARAMS.match(k)])
    path = re.sub(r"/+$", "", parts.path) or ""
    if path.endswith(("/amp", "/index.html")):
        path = path.rsplit("/", 1)[0]
    return urlunsplit(("https", host, path, query, ""))


def domain_of(url: str) -> str:
    host = urlsplit(url or "").netloc.lower()
    return host[4:] if host.startswith("www.") else host


def item_id(venture: str, url: str, headline: str = "") -> str:
    key = f"{venture.lower()}|{clean_url(url) or normalize_headline(headline)}"
    return hashlib.sha1(key.encode()).hexdigest()[:16]


# ---------- headlines ----------

def normalize_headline(h: str) -> str:
    h = unicodedata.normalize("NFKD", h or "").lower()
    h = re.sub(r"\s[-|–—]\s[^-|–—]{2,60}$", "", h)  # drop " - Publisher Name" endings
    h = re.sub(r"[^\w\s]", " ", h)
    return " ".join(h.split())


def same_headline(a: str, b: str, threshold: float = 85) -> bool:
    na, nb = normalize_headline(a), normalize_headline(b)
    if not na or not nb:
        return False
    return fuzz.token_sort_ratio(na, nb) >= threshold


# ---------- names in text ----------

@lru_cache(maxsize=20000)
def _phrase_re(phrase: str) -> re.Pattern:
    words = [re.escape(w) for w in phrase.split()]
    return re.compile(r"(?<![\w-])" + r"[\s\-]+".join(words) + r"(?![\w-])", re.I)


def mentions(text: str, phrase: str) -> bool:
    return bool(phrase) and bool(_phrase_re(phrase).search(text or ""))


def search_name(name: str) -> str:
    """'Bloom (A. Founder)' -> 'Bloom'. A note in brackets keeps two
    same-named ventures apart in the Sheet but is not part of the name."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", name or "").strip()


def venture_names(v: dict) -> list[str]:
    out = []
    for n in [v["venture_name"], *v.get("aliases", [])]:
        n = search_name(n)
        if n and n not in out:
            out.append(n)
    return out


def _distinctive(name: str) -> bool:
    """Names that are unlikely to be ordinary words: digits, or mixed-case
    capitals inside a word (ZentrixQL, BrightPath, 4tune). ALL-CAPS names like
    "BLOOM" are not distinctive: articles write them as "Bloom" or "bloom"."""
    if any(ch.isdigit() for ch in name):
        return True
    return any(any(ch.isupper() for ch in w[1:]) and not w.isupper() for w in name.split())


def name_mentioned(text: str, name: str, founders: list[str] | None = None,
                   headline: bool = False) -> bool:
    """Like mentions(), but stricter for names made of ordinary words
    ("Glimmer", "Anything", "Bloom", "Dinner Party"):
      - every word must be capitalized in the text ("a glimmer of hope" and
        "the dinner party" do not count), and
      - a one-word name that only ever appears at the start of a sentence (where
        every word is capitalized) also needs a founder named in the text.
    headline=True: a search engine already matched the name, and headlines often
    start with the company name, so the start-of-sentence rule is skipped."""
    if _distinctive(name):
        return mentions(text, name)
    text = text or ""
    sentence_start_only = False
    one_word = len(name.split()) == 1
    for m in _phrase_re(name).finditer(text):
        if not all(w[0].isupper() for w in re.split(r"[\s\-]+", m.group(0)) if w):
            continue
        before = text[:m.start()].rstrip(" \t\"'“‘(")
        if one_word and not headline and (before == "" or before[-1] in ".!?:\n"):
            sentence_start_only = True
            continue
        return True  # capitalized in the middle of a sentence: a real name
    return sentence_start_only and bool(founders) and bool(founder_found(text, founders))


def founder_found(text: str, founders: list[str]) -> list[str]:
    found = []
    for f in founders:
        parts = [p for p in f.replace(".", " ").split() if len(p) > 1]
        if len(parts) < 2:
            continue  # a first name plus an initial is too vague to match on
        full = " ".join(parts)
        reverse = " ".join([parts[-1], *parts[:-1]])
        # first + last with up to two middle names/initials between ("Jane Q. Doe")
        first_last = re.compile(r"(?<![\w-])" + re.escape(parts[0]) + r"(?:\s+[\w.]+){0,2}?\s+"
                                + re.escape(parts[-1]) + r"(?![\w-])", re.I)
        if mentions(text, full) or mentions(text, reverse) or first_last.search(text or ""):
            found.append(f)
    return found


def website_found(text: str, website: str) -> bool:
    d = domain_of(website)
    return bool(d) and d.lower() in (text or "").lower()


# ---------- sources ----------

def _domain_list(group: str) -> list[str]:
    return [d.lower() for d in (cfg()["sources"].get(group, {}) or {}).get("domains", []) or []]


def source_type(url: str, publisher_url: str = "") -> str:
    """northeastern / boston_startup_finance / national_business / other / blocked"""
    full = (urlsplit(publisher_url or url).netloc + urlsplit(publisher_url or url).path).lower()
    full = full[4:] if full.startswith("www.") else full
    host = full.split("/")[0]
    for group in ("blocked", "northeastern", "boston_startup_finance", "national_business"):
        for d in _domain_list(group):
            if "/" in d:
                if full.startswith(d):
                    return group
            elif host == d or host.endswith("." + d):
                return group
    return "other"


def is_northeastern_venture_context(text: str) -> bool:
    return bool(NORTHEASTERN_WORDS.search(text or ""))


def relevance(v: dict, text: str, *, source: str, search_confirmed: bool = False,
              headline: bool = False) -> dict:
    """Spec rule: keep only if the venture name appears AND at least one of: a
    founder name, the website, or Northeastern.

    Returns {"level": strong|northeastern|search_confirmed|weak|none, "why": ...}
    """
    name_hit = next((n for n in venture_names(v) if name_mentioned(text, n, v.get("founders"), headline=headline)), None)
    if not name_hit and not search_confirmed:
        return {"level": "none", "why": "venture name not found"}
    founders = founder_found(text, v.get("founders", []))
    if founders:
        return {"level": "strong", "why": "founder: " + ", ".join(founders)}
    if website_found(text, v.get("website", "")):
        return {"level": "strong", "why": "website mentioned"}
    if source == "northeastern" or is_northeastern_venture_context(text):
        return {"level": "northeastern", "why": "Northeastern source/mention"}
    if search_confirmed:
        return {"level": "search_confirmed", "why": "search matched name with founder/Northeastern"}
    if STARTUP_WORDS.search(text or ""):
        return {"level": "weak", "why": "name only (startup wording)"}
    return {"level": "none", "why": "name only, no startup context"}
