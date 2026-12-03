"""Runs the agent. Commands (run from the project folder):

  .venv/bin/python -m agent.main check              # test every connection, post nothing
  .venv/bin/python -m agent.main import-ventures    # copy the spreadsheet into the Ventures tab
  .venv/bin/python -m agent.main collect            # today's searches (runs daily on GitHub)
  .venv/bin/python -m agent.main digest --dry-run   # print this week's digest, post nothing
  .venv/bin/python -m agent.main digest --test-channel   # post to the private test channel
  .venv/bin/python -m agent.main digest             # post to the marketing channel

Add --local to any command to use test files in data/ instead of the Google Sheet.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import traceback
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agent import extract as ex
from agent import search_news as sn
from agent import search_sec as sec
from agent.config import IN_CI, cfg, env, say
from agent.matching import clean_url
from agent.polite_http import PoliteClient
from agent.score_dedupe import dedupe_for_digest, score
from agent.slack_post import build_message, post, post_error_notice
from agent.store import import_ventures, open_store

EASTERN = ZoneInfo("America/New_York")
ORDER = ["none", "weak", "search_confirmed", "northeastern", "strong"]


def now_et() -> datetime:
    return datetime.now(EASTERN)


def _bucket(name: str, n: int) -> int:
    return int(hashlib.md5(name.lower().encode()).hexdigest(), 16) % n


def todays_slice(ventures: list[dict], today: datetime) -> tuple[list[dict], list[dict]]:
    """Google News: each venture once a week (1/7 of them each day).
    Tavily: each venture once every N weeks."""
    day = today.date().toordinal()
    rot_days = 7 * int(cfg()["run"].get("web_search_rotation_weeks", 4))
    gn = [v for v in ventures if _bucket(v["venture_name"], 7) == day % 7]
    tv = [v for v in ventures if _bucket(v["venture_name"] + "|tavily", rot_days) == day % rot_days]
    return gn, tv


def _strip(c: dict) -> dict:
    out = {k: v for k, v in c.items() if not k.startswith("_") and k != "details"}
    if "details" in c:
        out["details_json"] = json.dumps(c["details"], ensure_ascii=False)
    return out


# ---------------- collect ----------------

def collect(args) -> dict:
    store = open_store(args.local)
    ventures = store.get_ventures()
    if args.venture:
        ventures = [v for v in ventures if v["venture_name"].lower() == args.venture.lower()]
    by_name = {v["venture_name"]: v for v in ventures}
    existing = store.get("Candidates")
    known_ids = {c["id"] for c in existing}
    history = store.get("History")
    posted_urls = {h["clean_url"] for h in history if h.get("clean_url")}
    hist_by_v: dict[str, list[dict]] = {}
    for h in history:
        hist_by_v.setdefault(h["venture_name"].lower(), []).append(h)

    stats = {"errors": [], "notes": [], "claude_calls": 0}
    client = PoliteClient()
    if args.all:  # everyone now, Google News only (about 5 hours at 30 seconds per search)
        gn_slice, tv_slice = ventures, []
    else:
        gn_slice, tv_slice = todays_slice(ventures, now_et())
    if args.limit:
        gn_slice, tv_slice = gn_slice[:args.limit], tv_slice[:max(1, args.limit // 4)]
    if not env("TAVILY_API_KEY"):
        tv_slice = []
        stats["notes"].append("Tavily skipped: no key")
    if not cfg()["sources"].get("google_news", {}).get("enabled", True):
        gn_slice = []
    say(f"Collect: {len(ventures)} ventures; Google News today: {len(gn_slice)}; "
        f"web search today: {len(tv_slice)}; one request every {client.gap:g}s")

    # Results are saved after each step and after every 20 ventures, so a run that is
    # cut off part-way keeps everything it found up to that point.
    total = {"found": 0, "new": 0, "ready": 0, "review": 0, "dropped": 0}

    def run_step(found: list[dict]) -> None:
        r = _process(found, store, by_name, known_ids, posted_urls, hist_by_v, client, stats, args)
        for k in total:
            total[k] += r[k]

    try:
        if not args.skip_feeds:
            found = []
            try:
                found = sn.site_feeds(client, ventures, stats)
            except Exception as e:
                stats["errors"].append(f"site feeds: {type(e).__name__}")
            say(f"  site feeds: {stats.get('feed_posts', 0)} posts read, {len(found)} venture matches")
            run_step(found)
        if not args.skip_sec:
            got = []
            try:
                got = sec.search_sec(sec.sec_client(), ventures, stats, known_ids=known_ids)
                say(f"  SEC: {stats.get('sec_form_d_scanned', 0)} Form D filings scanned, {len(got)} matches")
            except Exception as e:
                stats["errors"].append(f"SEC: {type(e).__name__}")
            run_step(got)
        for start in range(0, len(gn_slice), 20):
            found = []
            for v in gn_slice[start:start + 20]:
                try:
                    found += sn.google_news(client, v)
                except Exception as e:
                    stats["errors"].append(f"Google News: {type(e).__name__}")
            say(f"  Google News: {min(start + 20, len(gn_slice))}/{len(gn_slice)} ventures searched")
            run_step(found)
        for start in range(0, len(tv_slice), 20):
            found = []
            for v in tv_slice[start:start + 20]:
                try:
                    found += sn.tavily(client, v)
                except Exception as e:
                    stats["errors"].append(f"Tavily: {type(e).__name__}")
            say(f"  web search: {min(start + 20, len(tv_slice))}/{len(tv_slice)} ventures searched")
            run_step(found)
    finally:
        say(f"Collect done: {total['ready']} ready for Tuesday, {total['review']} held for review, "
            f"{total['dropped']} dropped, {stats.get('articles_read', 0)} articles read, "
            f"{stats['claude_calls']} Claude calls, {len(stats['errors'])} errors")
        if not args.dry_run:
            store.append("Run Log", [{
                "run_at": now_et().strftime("%Y-%m-%d %H:%M"), "run_type": "collect",
                "ventures_searched": len(gn_slice) + len(tv_slice), "results_found": total["found"],
                "kept": total["ready"], "merged": "", "held_for_review": total["review"],
                "web_requests": client.requests_made,
                "errors": "; ".join(sorted(set(stats["errors"])))[:2000],
                "notes": "; ".join(stats["notes"])}])
    return total


def _process(found, store, by_name, known_ids, posted_urls, hist_by_v, client, stats, args,
             follow_up_round: bool = False) -> dict:
    # Same link found twice today, or already seen on an earlier day -> skip
    fresh, seen = [], set()
    for c in found:
        if c["id"] in known_ids or c["id"] in seen or (c["clean_url"] and c["clean_url"] in posted_urls):
            continue
        seen.add(c["id"])
        fresh.append(c)
    if not fresh:
        return {"found": len(found), "new": 0, "ready": 0, "review": 0, "dropped": 0}

    # Read full articles where the spec says to (major press, Northeastern, funding/deal news)
    fetched = 0
    for c in fresh:
        if c["match_level"] != "none" and sn.needs_full_text(c):
            try:
                c["_text"] = sn.fetch_text(client, c["url"])
                fetched += bool(c["_text"])
            except Exception:
                c["_text"] = ""
            sn.recheck_with_text(c, by_name[c["venture_name"]])
    stats["articles_read"] = stats.get("articles_read", 0) + fetched

    to_extract, review, dropped = [], [], []
    for c in fresh:
        if c["match_level"] in ("strong", "northeastern", "search_confirmed"):
            to_extract.append(c)
        elif c["match_level"] == "weak" and (c["source_type"] == "sec_filing" or sn.looks_like_startup_news(c)):
            c["status"] = "review"
            review.append(c)
        else:
            c["status"] = "dropped"
            dropped.append(c)

    ex.extract(to_extract, by_name, hist_by_v, stats)
    keep_at = float(cfg()["run"].get("min_relevance_for_slack", 0.6))
    review_at = float(cfg()["run"].get("min_relevance_for_review", 0.3))
    for c in to_extract:
        if c["relevance"] >= keep_at:
            c["status"] = "ready"
        elif c["relevance"] >= review_at:
            c["status"] = "review"
            c["match_why"] += f"; relevance {c['relevance']:.2f}"
            review.append(c)
        else:
            c["status"] = "dropped"
        c["score_preview"] = score(c)

    # Northeastern deep dive: one follow-up search on new funding/partners it mentions
    follow = []
    if not follow_up_round and not args.dry_run:
        queries = []
        for c in to_extract:
            if c["source_type"] == "northeastern" and c["status"] == "ready":
                for q in (c["details"].get("follow_up_queries") or [])[:1]:
                    queries.append((c["venture_name"], q))
        for vname, q in queries[:int(cfg()["run"].get("max_follow_up_searches", 5))]:
            v = dict(by_name[vname])
            try:
                follow += sn.google_news(client, {**v, "_query": q})
            except Exception as e:
                stats["errors"].append(f"follow-up search: {type(e).__name__}")

    # (an extracted item can also be in `review`, so de-duplicate by object)
    all_new = list({id(c): c for c in to_extract + review + dropped}.values())
    ready = [c for c in all_new if c["status"] == "ready"]
    if args.dry_run:
        _print_preview(ready, review)
    else:
        store.append("Candidates", [_strip(c) for c in all_new])
        store.append("Needs Review", [{"found_at": c["found_at"], "venture_name": c["venture_name"],
                                       "headline": c["headline"], "url": c["url"],
                                       "source_name": c["source_name"], "reason": c["match_why"]}
                                      for c in review])
    known_ids.update(c["id"] for c in all_new)

    result = {"found": len(found), "new": len(fresh), "ready": len(ready),
              "review": len(review), "dropped": len(dropped)}
    if follow:
        sub = _process(follow, store, by_name, known_ids, posted_urls, hist_by_v, client, stats, args,
                       follow_up_round=True)
        for k in result:
            result[k] += sub[k]
    return result


def _print_preview(ready: list[dict], review: list[dict]) -> None:
    if IN_CI:
        return
    print("\n--- Ready for the digest ---")
    for c in sorted(ready, key=score, reverse=True):
        print(f"[{score(c):.2f}] {c['venture_name']} | {c['source_name']} | {c['tldr']}\n        {c['url']}")
    print("\n--- Held for review ---")
    for c in review:
        print(f"{c['venture_name']} | {c['headline']} ({c['match_why']})")


# ---------------- digest ----------------

def digest(args) -> None:
    today = now_et()
    store = open_store(args.local)
    log = store.get("Run Log")
    if args.scheduled:
        # GitHub's clock ignores daylight saving, so the workflow wakes every hour on
        # Tuesday morning and only the first run at/after the posting time posts.
        post_day = cfg()["digest"].get("post_day", "Tuesday")
        hh, mm = map(int, cfg()["digest"].get("post_time_eastern", "09:00").split(":"))
        if today.strftime("%A") != post_day or (today.hour, today.minute) < (hh, mm):
            say(f"Not time yet ({today:%A %H:%M} Eastern). Exiting.")
            return
        if any(r.get("run_type") == "digest" and str(r.get("run_at", "")).startswith(f"{today:%Y-%m-%d}")
               for r in log):
            say("Digest already posted today. Exiting.")
            return

    cands = store.get("Candidates")
    for c in cands:
        try:
            c["relevance"] = float(c.get("relevance") or 0)
        except ValueError:
            c["relevance"] = 0.0
    ready = [c for c in cands if c.get("status") == "ready"]
    history = store.get("History")
    events, counts = dedupe_for_digest(ready, history)

    last_digest = max((str(r["run_at"]) for r in log if r.get("run_type") == "digest"),
                      default=(today - timedelta(days=7)).strftime("%Y-%m-%d %H:%M"))
    held = sum(1 for r in store.get("Needs Review") if str(r.get("found_at", "")) >= last_digest)
    text = build_message(events, held, today.date(), store.link())

    mode = "dry run" if args.dry_run else ("test channel" if args.test_channel else "marketing channel")
    say(f"Digest: {len(events)} stories ({counts['merged']} merged, {counts['already_posted']} already "
        f"posted, {counts['updates']} updates), {held} held for review -> {mode}")
    if args.dry_run:
        if not IN_CI:
            print("\n" + text + "\n")
        return

    post(text, test_channel=args.test_channel)
    say("Posted to Slack.")
    if args.test_channel:
        return  # test posts do not count, so the real Tuesday post still includes everything

    stamp = today.strftime("%Y-%m-%d %H:%M")
    # Record the post FIRST, so even if a later step fails, the second Tuesday
    # wake-up (or a re-run) sees it and does not post the same digest again.
    store.append("Run Log", [{"run_at": stamp, "run_type": "digest", "ventures_searched": "",
                              "results_found": counts["ready"], "kept": len(events),
                              "merged": counts["merged"], "held_for_review": held,
                              "web_requests": 0, "errors": "", "notes": mode}])
    hist_rows = []
    for e in events:
        key = f"{e['venture_name'].lower()}|{e['items'][0]['id']}"
        for x in e["items"]:
            d = x.get("details") or {}
            hist_rows.append({"posted_at": stamp, "digest_week": f"{today:%Y-%m-%d}",
                              "venture_name": x["venture_name"], "event_key": key,
                              "headline": x["headline"], "clean_url": x.get("clean_url") or clean_url(x["url"]),
                              "source_name": x["source_name"], "news_type": x.get("news_type", ""),
                              "tldr": e["tldr"], "details_json": json.dumps(d, ensure_ascii=False)})
    store.append("History", hist_rows)

    posted_ids = {x["id"] for e in events for x in e["items"]}
    # Keep 60 days of finds, so items already looked at are not found and checked again
    cutoff = (today - timedelta(days=60)).strftime("%Y-%m-%d")
    keep = []
    for c in cands:
        if c.get("status") == "ready":
            c["status"] = "posted" if c["id"] in posted_ids else "skipped"
        if str(c.get("found_at", "")) >= cutoff:
            keep.append(c)
    store.replace("Candidates", keep)


# ---------------- check ----------------

def check(args) -> None:
    """Tests each connection and says, in plain words, what works."""
    ok = True

    def line(good: bool, what: str, fix: str = "") -> None:
        nonlocal ok
        ok &= good
        print(("  OK    " if good else "  NOT OK ") + what + ("" if good else f"\n          -> {fix}"))

    print("Checking connections:")
    try:
        store = open_store(args.local)
        n = len(store.get_ventures())
        line(True, f"Google Sheet ({n} active ventures in the Ventures tab)")
    except Exception as e:
        line(False, "Google Sheet", f"{type(e).__name__}: {str(e)[:160]}")

    c = sec.sec_client()
    if c is None:
        line(False, "SEC EDGAR", "add SEC_CONTACT_EMAIL to .env")
    else:
        r = c.get("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=D&count=10&output=atom")
        line(r is not None and r.status_code == 200, "SEC EDGAR", f"SEC answered {getattr(r, 'status_code', 'nothing')}")

    line(bool(env("TAVILY_API_KEY")), "Tavily key present", "add TAVILY_API_KEY to .env (optional)")

    binary = ex.find_claude()
    if not binary:
        line(False, "Claude Code", "Claude Code program not found")
    else:
        try:
            got = ex._run_claude(binary, 'Return {"items":[{"id":"x","relevance_confidence":1,'
                                         '"news_type":"other","one_line_tldr":"ok"}]}')
            line(bool(got), "Claude Code (signed in)")
        except Exception as e:
            line(False, "Claude Code", "double-click scripts/Get Claude token.command and paste the token "
                                       f"into .env as CLAUDE_CODE_OAUTH_TOKEN ({type(e).__name__})")

    line(bool(env("SLACK_TEST_WEBHOOK_URL")), "Slack test channel webhook present", "add SLACK_TEST_WEBHOOK_URL (later)")
    line(bool(env("SLACK_WEBHOOK_URL")), "Slack marketing channel webhook present", "add SLACK_WEBHOOK_URL (last step)")
    print("All good." if ok else "Some items are not set up yet (that's expected until every step is done).")


def main() -> int:
    p = argparse.ArgumentParser(description="Venture News agent")
    p.add_argument("command", choices=["collect", "digest", "import-ventures", "check"])
    p.add_argument("--local", action="store_true", help="use data/ test files instead of Google Sheets")
    p.add_argument("--dry-run", action="store_true", help="print results, save and post nothing")
    p.add_argument("--test-channel", action="store_true", help="post to the private test channel")
    p.add_argument("--scheduled", action="store_true", help="(GitHub) only post at the configured time")
    p.add_argument("--all", action="store_true", help="search every venture now, not just today's share")
    p.add_argument("--limit", type=int, default=0, help="only search the first N ventures (testing)")
    p.add_argument("--venture", default="", help="only this venture (testing)")
    p.add_argument("--skip-feeds", action="store_true")
    p.add_argument("--skip-sec", action="store_true")
    args = p.parse_args()
    if IN_CI and args.command in ("collect", "digest") and not env("GOOGLE_SHEET_ID"):
        print("Setup is not finished yet (no Google Sheet connected), so there is nothing to do. Skipping.")
        return 0
    try:
        if args.command == "collect":
            collect(args)
        elif args.command == "digest":
            digest(args)
        elif args.command == "import-ventures":
            print(import_ventures(open_store(args.local)))
        else:
            check(args)
        return 0
    except Exception as e:
        summary = f"{args.command} failed: {type(e).__name__}"
        print(summary)
        if IN_CI:  # public log: show where it failed, but not the message (it may name a venture)
            for fr in traceback.extract_tb(e.__traceback__)[-6:]:
                print(f"  at {fr.filename.split('/')[-1]}:{fr.lineno} in {fr.name}")
        else:
            traceback.print_exc()
        if not args.dry_run:
            post_error_notice(summary + " (see the GitHub Actions log)")
        return 1


if __name__ == "__main__":
    sys.exit(main())
