"""Phase 3: SEC EDGAR (free, no key).

Startups that raise money usually file a "Form D". Instead of searching the SEC
once per venture (500+ searches), the agent downloads the SEC's daily list of
ALL filings (one small file per day), and checks every venture name against it
on this computer. Only when a name matches does it open that one filing to
read the amounts and the people listed, and confirm a founder is named.

The SEC requires every visitor to say who they are: a name and contact email
(SEC_CONTACT_EMAIL). Without it the SEC refuses the request.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

from agent.config import env
from agent.matching import founder_found, item_id, venture_names
from agent.polite_http import PoliteClient
from agent.search_news import candidate

SEC = "https://www.sec.gov"
LEGAL_ENDINGS = re.compile(r"\b(inc|incorporated|llc|l l c|corp|corporation|co|company|ltd|limited|"
                           r"lp|l p|pbc|plc|holdings?|technologies|technology|labs?|ai)\b")
IDX_LINE = re.compile(r"^(D|D/A)\s+(.+?)\s+(\d{1,10})\s+(\d{8}|\d{4}-\d{2}-\d{2})\s+(edgar/\S+)\s*$")


def sec_client() -> PoliteClient | None:
    email = env("SEC_CONTACT_EMAIL")
    if not email:
        return None
    return PoliteClient(user_agent=f"VentureNewsDigest {email}")


def norm_company(name: str) -> str:
    n = re.sub(r"[^a-z0-9 ]", " ", name.lower().replace("&", " and "))
    n = LEGAL_ENDINGS.sub(" ", n)
    return " ".join(n.split())


def parse_form_index(text: str) -> list[dict]:
    """Rows of form type D / D-A from a daily form.YYYYMMDD.idx file."""
    rows = []
    for line in text.splitlines():
        m = IDX_LINE.match(line)
        if m:
            rows.append({"form": m.group(1), "company": m.group(2).strip(), "cik": m.group(3),
                         "date_filed": m.group(4).replace("-", ""), "file": m.group(5)})
    return rows


def daily_index_url(d: date) -> str:
    q = (d.month - 1) // 3 + 1
    return f"{SEC}/Archives/edgar/daily-index/{d.year}/QTR{q}/form.{d:%Y%m%d}.idx"


def filing_urls(row: dict) -> tuple[str, str]:
    """(primary_doc.xml URL, human-readable filing page URL)"""
    accession = row["file"].rsplit("/", 1)[-1].replace(".txt", "")
    folder = f"{SEC}/Archives/edgar/data/{int(row['cik'])}/{accession.replace('-', '')}"
    return f"{folder}/primary_doc.xml", f"{folder}/{accession}-index.htm"


def _t(el, path: str) -> str:
    if el is None:
        return ""
    found = el.find(path)
    return (found.text or "").strip() if found is not None and found.text else ""


def parse_form_d(xml_text: str) -> dict:
    root = ET.fromstring(xml_text)
    for el in root.iter():  # drop XML namespaces so paths are simple
        if "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    issuer = root.find("primaryIssuer")
    offering = root.find("offeringData")
    people = []
    for p in root.findall("relatedPersonsList/relatedPersonInfo"):
        nm = " ".join(x for x in [_t(p, "relatedPersonName/firstName"),
                                  _t(p, "relatedPersonName/middleName"),
                                  _t(p, "relatedPersonName/lastName")] if x)
        if nm:
            people.append(nm)
    first_sale = _t(offering, "typeOfFiling/dateOfFirstSale/value")
    if not first_sale and _t(offering, "typeOfFiling/dateOfFirstSale/yetToOccur"):
        first_sale = "yet to occur"
    sec_types = [el.tag.replace("is", "").replace("Type", "").lower()
                 for el in (offering.find("typesOfSecuritiesOffered") if offering is not None
                            and offering.find("typesOfSecuritiesOffered") is not None else [])
                 if (el.text or "").strip().lower() == "true"]
    return {
        "entity_name": _t(issuer, "entityName"),
        "city": _t(issuer, "issuerAddress/city"),
        "state": _t(issuer, "issuerAddress/stateOrCountry"),
        "related_people": people,
        "industry": _t(offering, "industryGroup/industryGroupType"),
        "is_amendment": _t(offering, "typeOfFiling/newOrAmendment/isAmendment").lower() == "true",
        "date_of_first_sale": first_sale,
        "security_types": sec_types,
        "total_offering_amount": _t(offering, "offeringSalesAmounts/totalOfferingAmount"),
        "total_amount_sold": _t(offering, "offeringSalesAmounts/totalAmountSold"),
        "total_remaining": _t(offering, "offeringSalesAmounts/totalRemaining"),
    }


def money(s: str) -> str:
    if not s or not re.fullmatch(r"\d+(\.\d+)?", s):
        return s.lower() if s else ""
    n = float(s)
    if n >= 1e9:
        return f"${n / 1e9:.1f}B".replace(".0B", "B")
    if n >= 1e6:
        return f"${n / 1e6:.1f}M".replace(".0M", "M")
    if n >= 1e3:
        return f"${n / 1e3:.0f}K"
    return f"${n:.0f}"


def form_d_tldr(d: dict) -> str:
    kind = " and ".join(d["security_types"][:2]) or "securities"
    sold, total = money(d["total_amount_sold"]), money(d["total_offering_amount"])
    amended = "Amended Form D" if d["is_amendment"] else "Form D"
    if sold and total and total != "indefinite":
        main = f"{amended} shows {sold} sold of a {total} {kind} offering"
    elif sold:
        main = f"{amended} shows {sold} sold in a {kind} offering"
    else:
        main = f"{amended} filed for a {kind} offering"
    if d["date_of_first_sale"] and d["date_of_first_sale"] != "yet to occur":
        main += f" (first sale {d['date_of_first_sale']})"
    return f"SEC filing: {main}."


def search_sec(client: PoliteClient | None, ventures: list[dict], stats: dict,
               days_back: int = 7, known_ids: set | None = None) -> list[dict]:
    if client is None:
        stats["notes"].append("SEC skipped: no SEC_CONTACT_EMAIL")
        return []
    names = {}
    for v in ventures:
        for n in venture_names(v):
            key = norm_company(n)
            if len(key) >= 3:
                names.setdefault(key, []).append(v)

    today = datetime.now(timezone.utc).date()
    rows = []
    for i in range(1, days_back + 1):
        d = today - timedelta(days=i)
        if d.weekday() >= 5:
            continue  # no filings on weekends
        r = client.get(daily_index_url(d))
        if r is not None and (r.status_code == 404 or (
                r.status_code == 403 and "<Code>AccessDenied</Code>" in r.text[:300])):
            continue  # holiday, or not published yet (SEC's storage says "AccessDenied" for missing files)
        if r is None or r.status_code != 200:
            stats["errors"].append(f"SEC daily index HTTP {getattr(r, 'status_code', 'no answer')}")
            continue
        rows += parse_form_index(r.text)
    stats["sec_form_d_scanned"] = len(rows)

    out = []
    for row in rows:
        for v in names.get(norm_company(row["company"]), []):
            xml_url, page_url = filing_urls(row)
            if known_ids and item_id(v["venture_name"], page_url) in known_ids:
                continue  # already looked at this filing on an earlier day
            r = client.get(xml_url)
            if r is None or r.status_code != 200:
                stats["errors"].append("SEC filing fetch failed")
                continue
            try:
                d = parse_form_d(r.text)
            except ET.ParseError:
                stats["errors"].append("SEC filing could not be read")
                continue
            founders = founder_found(" ; ".join(d["related_people"]), v.get("founders", []))
            rel = ({"level": "strong", "why": "founder listed in filing: " + ", ".join(founders)}
                   if founders else {"level": "weak", "why": "company name matches, founder not listed"})
            filed = row["date_filed"]
            c = candidate(v, stype="sec_filing", source_name="SEC",
                          headline=f"{row['company']} files "
                                   f"{'an amended Form D' if row['form'] == 'D/A' else 'a Form D'}",
                          url=page_url, published=f"{filed[:4]}-{filed[4:6]}-{filed[6:]}",
                          snippet=form_d_tldr(d), rel=rel)
            d["filing_date"] = c["published"]
            c["_sec"] = d
            out.append(c)
    return out
