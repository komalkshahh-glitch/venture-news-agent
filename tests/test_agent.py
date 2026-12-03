"""Basic tests. Run with:  .venv/bin/python -m pytest -q"""
from datetime import date, datetime, timedelta

from agent.extract import fallback_extract
from agent.load_ventures import dedupe_people, make_aliases, split_names
from agent.main import todays_slice
from agent.matching import (clean_url, name_mentioned, relevance, same_headline, source_type)
from agent.score_dedupe import _amount_key, already_posted, dedupe_for_digest, group_events, score
from agent.search_news import google_news_query
from agent.search_sec import form_d_tldr, norm_company, parse_form_d, parse_form_index
from agent.slack_post import build_message, short_tldr
from agent.store import LocalStore

ACME = {"venture_name": "Acme Robotics", "founders": ["Jane Doe", "John Smith"],
        "website": "https://acmerobotics.com", "aliases": ["Acme Robo"]}
GLIMMER = {"venture_name": "Glimmer", "founders": ["Pat Rivers"], "website": "", "aliases": []}


# ---------- URL cleaning ----------

def test_clean_url_removes_tracking_and_www():
    a = clean_url("https://www.techcrunch.com/2026/12/01/acme-raises/?utm_source=x&utm_medium=y&ref=hn")
    b = clean_url("http://techcrunch.com/2026/12/01/acme-raises")
    assert a == b == "https://techcrunch.com/2026/12/01/acme-raises"


def test_clean_url_keeps_real_query():
    assert clean_url("https://site.com/a?id=5&utm_campaign=z") == "https://site.com/a?id=5"


# ---------- headlines ----------

def test_same_headline_ignores_case_punctuation_and_publisher():
    assert same_headline("Acme Robotics raises $2M seed round - TechCrunch",
                         "acme robotics raises $2m seed round!")


def test_different_headlines_not_same():
    assert not same_headline("Acme Robotics raises $2M seed round", "Acme Robotics wins pitch competition")


# ---------- names / relevance ----------

def test_one_word_name_needs_capital():
    assert not name_mentioned("There is a glimmer of hope.", "Glimmer")
    assert name_mentioned("The startup Glimmer launched today.", "Glimmer")
    assert not name_mentioned("Glimmer, a startup, launched today.", "Glimmer")  # sentence start, no founder
    assert name_mentioned("Glimmer, by Pat Rivers, launched.", "Glimmer", ["Pat Rivers"])


def test_relevance_rule():
    assert relevance(ACME, "Acme Robotics, led by Jane Doe, raised money", source="other")["level"] == "strong"
    assert relevance(ACME, "Acme Robotics (acmerobotics.com) launched", source="other")["level"] == "strong"
    assert relevance(ACME, "Acme Robotics was in the IDEA program", source="northeastern")["level"] == "northeastern"
    assert relevance(ACME, "Acme Robotics startup raises funding", source="other")["level"] == "weak"
    assert relevance(ACME, "Acme Robotics stock fell", source="other")["level"] == "none"
    assert relevance(ACME, "A different story entirely", source="other")["level"] == "none"
    assert relevance(GLIMMER, "Glimmer bread prices rise", source="other")["level"] == "none"


def test_founder_name_reversed_order():
    v = {**ACME, "founders": ["Arjun K R"]}
    # too short parts are ignored, so this must not crash or match on "B"
    assert relevance(v, "Acme Robotics B news", source="other")["level"] in ("none", "weak")


def test_source_types():
    assert source_type("https://news.northeastern.edu/2026/12/01/x/") == "northeastern"
    assert source_type("https://huntnewsnu.com/123/x") == "northeastern"
    assert source_type("https://www.bizjournals.com/boston/inno/stories/x") == "boston_startup_finance"
    assert source_type("https://www.bizjournals.com/sanjose/news/x") == "other"
    assert source_type("https://www.reuters.com/x") == "national_business"
    assert source_type("https://randomblog.io/x") == "other"


def test_google_news_query_shape():
    q = google_news_query(ACME)
    assert q.startswith('("Acme Robotics" OR "Acme Robo") ("Jane Doe" OR "John Smith" OR "Northeastern")')
    assert q.endswith("when:7d")


# ---------- spreadsheet cleanup ----------

def test_founder_splitting_and_dedupe():
    assert split_names("Maya Lin, Omar Haddad, Dr. Rosa Park MD") == ["Maya Lin", "Omar Haddad", "Rosa Park"]
    assert dedupe_people(["Arjun K R", "K R Arjun"]) == ["Arjun K R"]


def test_aliases_drop_suffix():
    assert make_aliases("Quorvane AI", "") == []          # "Quorvane" alone could be anything
    assert make_aliases("BrightPath AI", "") == ["BrightPath"]
    assert make_aliases("Tavelo, Inc.", "") == ["Tavelo"]
    assert make_aliases("ZORP", "") == []


# ---------- SEC ----------

IDX = """Form Type   Company Name                                                  CIK         Date Filed  File Name
---------------------------------------------------------------------------------------------------------------------------------------------
D           ACME ROBOTICS, INC.                                           1999999     20261201    edgar/data/1999999/0001999999-26-000001.txt
D/A         Other Co LLC                                                  1888888     20261201    edgar/data/1888888/0001888888-26-000002.txt
10-K        Big Corp                                                      1777777     20261201    edgar/data/1777777/0001777777-26-000003.txt
"""

FORM_D = """<?xml version="1.0"?>
<edgarSubmission xmlns="http://www.sec.gov/edgar/formd">
 <primaryIssuer><entityName>ACME ROBOTICS, INC.</entityName>
  <issuerAddress><city>BOSTON</city><stateOrCountry>MA</stateOrCountry></issuerAddress></primaryIssuer>
 <relatedPersonsList>
  <relatedPersonInfo><relatedPersonName><firstName>Jane</firstName><lastName>Doe</lastName></relatedPersonName></relatedPersonInfo>
 </relatedPersonsList>
 <offeringData>
  <industryGroup><industryGroupType>Other Technology</industryGroupType></industryGroup>
  <typeOfFiling><newOrAmendment><isAmendment>false</isAmendment></newOrAmendment>
   <dateOfFirstSale><value>2026-11-15</value></dateOfFirstSale></typeOfFiling>
  <typesOfSecuritiesOffered><isEquityType>true</isEquityType></typesOfSecuritiesOffered>
  <offeringSalesAmounts><totalOfferingAmount>2500000</totalOfferingAmount>
   <totalAmountSold>2000000</totalAmountSold><totalRemaining>500000</totalRemaining></offeringSalesAmounts>
 </offeringData>
</edgarSubmission>"""


def test_parse_form_index_keeps_only_form_d():
    rows = parse_form_index(IDX)
    assert [r["form"] for r in rows] == ["D", "D/A"]
    assert rows[0]["cik"] == "1999999" and rows[0]["file"].endswith("000001.txt")


def test_company_name_normalizing():
    assert norm_company("ACME ROBOTICS, INC.") == norm_company("Acme Robotics") == "acme robotics"
    assert norm_company("Quorvane AI Inc") == norm_company("Quorvane")


def test_parse_form_d_and_tldr():
    d = parse_form_d(FORM_D)
    assert d["related_people"] == ["Jane Doe"]
    assert d["total_amount_sold"] == "2000000"
    assert form_d_tldr(d) == "SEC filing: Form D shows $2M sold of a $2.5M equity offering (first sale 2026-11-15)."


# ---------- dedupe and scoring ----------

def _c(i, venture="Acme Robotics", url="", headline="h", stype="other", ntype="funding", rel=0.9, **d):
    return {"id": str(i), "venture_name": venture, "url": url or f"https://s{i}.com/a",
            "clean_url": clean_url(url or f"https://s{i}.com/a"), "headline": headline,
            "source_type": stype, "source_name": f"Source {i}", "news_type": ntype,
            "relevance": rel, "extracted_by": "claude",
            "details": {"one_line_tldr": f"tldr {i}", **d}}


def test_amount_key():
    assert _amount_key("$2 million") == _amount_key("$2M") == "2m"


def test_same_round_merges_across_outlets_and_ranks_northeastern_first():
    a = _c(1, headline="Acme Robotics raises seed", stype="other", funding_amount="$2M", round="seed")
    b = _c(2, headline="Warehouse robot maker gets $2 million", stype="northeastern",
           funding_amount="$2 million", round="seed")
    c = _c(3, headline="Acme Robotics wins award", ntype="award")
    events = group_events([a, b, c])
    assert len(events) == 2
    funding = next(e for e in events if len(e["items"]) == 2)
    assert funding["items"][0]["source_type"] == "northeastern"
    assert funding["northeastern"]


def test_same_link_counted_once():
    a = _c(1, url="https://x.com/story?utm_source=a")
    b = _c(2, url="https://www.x.com/story/", ntype="award", headline="other words")
    assert len(group_events([a, b])) == 1


def test_northeastern_outranks_same_type():
    nu = _c(1, stype="northeastern", ntype="award")
    tc = _c(2, stype="boston_startup_finance", ntype="award")
    assert score(nu) > score(tc)


def test_history_blocks_repeats_and_allows_updates():
    hist = [{"venture_name": "Acme Robotics", "clean_url": "https://x.com/story", "headline": "Acme raises $2M",
             "news_type": "funding", "details_json": '{"funding_amount": "$2M", "investors": ["A Ventures"]}'}]
    same_link = _c(1, url="https://www.x.com/story?utm_source=z", headline="totally different")
    same_round = _c(2, headline="Acme closes round", funding_amount="$2 million", investors=["A Ventures"])
    new_info = _c(3, headline="Acme names investors", funding_amount="$2M", investors=["A Ventures", "B Capital"])
    assert already_posted(same_link, hist) == (True, False)
    assert already_posted(same_round, hist) == (True, False)
    assert already_posted(new_info, hist) == (False, True)


def test_running_twice_does_not_repost():
    items = [_c(1, headline="Acme raises seed", funding_amount="$2M")]
    events, _ = dedupe_for_digest(items, [])
    hist = [{"venture_name": "Acme Robotics", "clean_url": items[0]["clean_url"], "headline": "Acme raises seed",
             "news_type": "funding", "details_json": "{}"}]
    events2, counts = dedupe_for_digest(items, hist)
    assert len(events) == 1 and events2 == [] and counts["already_posted"] == 1


# ---------- Slack message ----------

def test_message_groups_by_venture_and_marks_northeastern():
    items = [_c(1, stype="northeastern", ntype="award", headline="a"),
             _c(2, ntype="product launch", headline="b"),
             _c(3, venture="GreenLeaf", ntype="award", headline="c", rel=0.7)]
    events, _ = dedupe_for_digest(items, [])
    msg = build_message(events, 1, date(2026, 12, 8))
    assert msg.count("*Acme Robotics*") == 1 and msg.count("*GreenLeaf*") == 1
    assert msg.index("*Acme Robotics*") < msg.index("*GreenLeaf*")
    assert ":red_circle:" in msg
    assert "_3 stories across 2 ventures. 1 item held for review._" in msg
    assert "Dec 1 to Dec 7" in msg


def test_empty_week_message():
    assert "No new coverage this week." in build_message([], 0, date(2026, 12, 8))


def test_tldr_capped_at_25_words():
    assert len(short_tldr(" ".join(["word"] * 40)).split()) == 25


def test_fallback_extract_finds_funding():
    c = {"id": "1", "headline": "Acme raises $2M seed round", "snippet": "", "match_level": "strong"}
    d = fallback_extract(c)
    assert d["news_type"] == "funding" and d["funding_amount"] == "$2M" and d["round"] == "seed"


# ---------- daily batches ----------

def test_every_venture_searched_once_a_week():
    ventures = [{"venture_name": f"V{i}"} for i in range(300)]
    start = datetime(2026, 12, 1)
    seen = []
    for d in range(7):
        gn, _ = todays_slice(ventures, start + timedelta(days=d))
        seen += [v["venture_name"] for v in gn]
    assert sorted(seen) == sorted(v["venture_name"] for v in ventures)


def test_local_store_roundtrip(tmp_path):
    s = LocalStore(tmp_path)
    s.append("History", [{"venture_name": "A", "headline": "h", "details_json": {"x": 1}}])
    assert s.get("History")[0]["details_json"] == '{"x": 1}'
    s.replace("History", [])
    assert s.get("History") == []


def test_sentence_start_common_word_needs_founder():
    v = {"venture_name": "Anything", "founders": ["Ada Lovelace"], "website": "", "aliases": []}
    satire = "Satire: ranking campus art. Anything about the statue is odd."
    assert relevance(v, satire, source="northeastern")["level"] == "none"
    assert relevance(v, satire + " Ada Lovelace founded it.", source="northeastern")["level"] == "strong"
    assert relevance(v, "The startup Anything raised money", source="northeastern")["level"] == "northeastern"
    # Headlines from a search engine may start with the name
    assert name_mentioned("Anything raises $1M seed", "Anything", headline=True)


def test_distinctive_names_match_anywhere():
    v = {"venture_name": "ZentrixQL", "founders": [], "website": "", "aliases": []}
    assert relevance(v, "ZentrixQL, a Northeastern startup, launched", source="other")["level"] == "northeastern"


def test_founder_with_middle_name_in_sec_filing():
    from agent.matching import founder_found
    assert founder_found("Jane Q. Doe ; Bob Ray", ["Jane Doe"]) == ["Jane Doe"]


def test_bracket_note_not_searched():
    from agent.matching import venture_names
    assert venture_names({"venture_name": "Bloom (Pat Rivers)", "aliases": ["Bloom"]}) == ["Bloom"]
    assert google_news_query({"venture_name": "Bloom (Pat Rivers)", "founders": ["Pat Rivers"],
                              "aliases": []}).startswith('"Bloom" ("Pat Rivers" OR "Northeastern")')


def test_different_hires_stay_separate():
    a = _c(1, ntype="hiring or leadership change", headline="x one", event_summary="hires new CTO")
    b = _c(2, ntype="hiring or leadership change", headline="y two", event_summary="hires new CFO")
    assert len(group_events([a, b])) == 2
    c = _c(3, ntype="award", headline="p", event_summary="wins pitch competition")
    d = _c(4, ntype="award", headline="q", event_summary="wins Husky Startup Challenge pitch competition")
    assert len(group_events([c, d])) == 2


def test_same_event_summary_merges():
    a = _c(1, ntype="partnership", headline="x one", event_summary="partners with BigBox Logistics on robots")
    b = _c(2, ntype="partnership", headline="y two", event_summary="partners with BigBox Logistics on warehouse robots")
    assert len(group_events([a, b])) == 1


def test_dates_in_any_format():
    from agent.search_news import to_ymd
    assert to_ymd("2026-12-01T10:00:00Z") == "2026-12-01"
    assert to_ymd("Tue, 01 Dec 2026 19:42:47 GMT") == "2026-12-01"
    assert to_ymd("garbage") == ""


def test_index_line_with_single_space_before_cik():
    line = "D           A VERY LONG COMPANY NAME THAT FILLS THE WHOLE COLUMN HOLDINGS 1999999     20261201    edgar/data/1999999/0001999999-26-000001.txt"
    rows = parse_form_index(line)
    assert rows and rows[0]["cik"] == "1999999" and rows[0]["company"].endswith("HOLDINGS")


# ---------- Google Sheets code, against a pretend Sheet ----------

class FakeWS:
    def __init__(self, title, rows=None):
        self.title, self.grid = title, [list(r) for r in (rows or [])]
        self.row_count, self.col_count = max(200, len(self.grid)), 26

    def row_values(self, n):
        return self.grid[n - 1] if len(self.grid) >= n else []

    def update(self, values, rng, value_input_option=None):
        start = int(rng[1:]) - 1
        while len(self.grid) < start + len(values):
            self.grid.append([])
        for i, row in enumerate(values):
            self.grid[start + i] = list(row)

    def freeze(self, rows=0):
        pass

    def add_cols(self, n):
        self.col_count += n

    def add_rows(self, n):
        self.row_count += n

    def append_rows(self, rows, value_input_option=None, table_range=None):
        self.grid += [list(r) for r in rows]

    def batch_clear(self, ranges):
        first = int("".join(ch for ch in ranges[0].split(":")[0] if ch.isdigit()))
        self.grid = self.grid[:first - 1]

    def get_all_values(self):
        return self.grid

    def get_all_records(self, expected_headers=None, default_blank="", numericise_ignore=None):
        head = self.grid[0]
        return [{h: (r[i] if i < len(r) else default_blank) for i, h in enumerate(head)} for r in self.grid[1:]]


class FakeSheet:
    id = "fake"

    def __init__(self, tabs):
        self.tabs = tabs

    def worksheets(self):
        return list(self.tabs.values())

    def worksheet(self, t):
        return self.tabs[t]

    def add_worksheet(self, title, rows, cols):
        self.tabs[title] = FakeWS(title)
        return self.tabs[title]

    def del_worksheet(self, ws):
        self.tabs.pop(ws.title)


def _sheet_store(tabs):
    from agent.store import SheetStore
    s = SheetStore.__new__(SheetStore)
    s.sh = FakeSheet(tabs)
    s._retry = lambda fn, *a, **kw: fn(*a, **kw)
    s._ensure_tabs()
    return s


def test_sheet_store_creates_tabs_and_keeps_user_columns():
    from agent.store import TABS
    # Komal added a "notes" column and moved columns around in Ventures
    ventures = FakeWS("Ventures", [["notes", "venture_name", "founders", "active"],
                                   ["great team", "Bloom", "Pat Rivers", "yes"]])
    s = _sheet_store({"Sheet1": FakeWS("Sheet1"), "Ventures": ventures})
    assert set(s.sh.tabs) == set(TABS)  # empty Sheet1 removed, all tabs created
    v = s.get_ventures()
    assert v[0]["venture_name"] == "Bloom" and v[0]["founders"] == ["Pat Rivers"]
    assert ventures.grid[1][0] == "great team"  # data not moved
    s.append("Ventures", [{"venture_name": "Glimmer", "founders": "A B", "active": "yes"}])
    assert [x["venture_name"] for x in s.get_ventures()] == ["Bloom", "Glimmer"]


def test_sheet_store_replace_shrinks_without_emptying_first():
    s = _sheet_store({})
    s.append("Candidates", [{"id": str(i), "headline": f"h{i}"} for i in range(5)])
    s.replace("Candidates", [{"id": "9", "headline": "kept"}])
    rows = s.get("Candidates")
    assert [r["id"] for r in rows] == ["9"] and rows[0]["headline"] == "kept"


def test_all_caps_and_multiword_ordinary_names():
    bloom = {"venture_name": "BLOOM", "founders": ["Pat Rivers"], "website": "", "aliases": []}
    assert relevance(bloom, "Flowers bloom in spring at Northeastern", source="northeastern")["level"] == "none"
    assert relevance(bloom, "The startup Bloom, from Northeastern, launched", source="other")["level"] == "northeastern"
    assert not name_mentioned("the 2028 race is close", "RACE", headline=True)
    party = {"venture_name": "Dinner Party", "founders": ["Pat Rivers"], "website": "", "aliases": []}
    assert relevance(party, "We hosted a dinner party at Northeastern", source="northeastern")["level"] == "none"
    assert relevance(party, "Dinner Party, a Northeastern startup, raised money", source="other")["level"] == "northeastern"


def test_sec_filing_gets_its_own_line_and_richest_tldr_wins():
    news = _c(1, stype="boston_startup_finance", headline="Acme raises seed", funding_amount="$2M",
              round="seed", investors=["Example Ventures"])
    nu = _c(2, stype="northeastern", headline="Grads raise money", funding_amount="$2 million")
    sec = _c(3, stype="sec_filing", headline="ACME files a Form D", funding_amount="$2M")
    events = group_events([news, nu, sec])
    assert len(events) == 2
    merged = next(e for e in events if len(e["items"]) == 2)
    assert merged["tldr"] == "tldr 1" and merged["items"][0]["source_type"] == "northeastern"
