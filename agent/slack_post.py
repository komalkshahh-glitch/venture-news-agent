"""Phase 7: write the weekly message and post it to Slack."""
from __future__ import annotations

from datetime import date, timedelta

import httpx

from agent.config import cfg, env
from agent.score_dedupe import order_by_venture


def esc(s: str) -> str:
    """Slack needs &, < and > written specially."""
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def short_tldr(s: str, max_words: int = 25) -> str:
    words = " ".join((s or "").split()).split(" ")
    return " ".join(words[:max_words]).rstrip(",;:") + ("…" if len(words) > max_words else "")


def week_label(today: date) -> str:
    start, end = today - timedelta(days=7), today - timedelta(days=1)
    return f"{start:%b} {start.day} to {end:%b} {end.day}"


def build_message(events: list[dict], held_for_review: int, today: date, sheet_link: str = "") -> str:
    d = cfg()["digest"]
    marker = d.get("northeastern_marker", ":red_circle:")
    max_stories = int(d.get("max_stories", 20))
    lines = [f"*Venture News Weekly | {week_label(today)}*", ""]

    if not events:
        lines.append("No new coverage this week.")
        if held_for_review:
            lines += ["", f"_{held_for_review} item{'s' if held_for_review != 1 else ''} held for review._"]
        return "\n".join(lines)

    shown = 0
    ventures_shown = 0
    for venture, evs in order_by_venture(events):
        if shown >= max_stories:
            break
        lines.append(f"*{esc(venture)}*")
        ventures_shown += 1
        for e in evs:
            if shown >= max_stories:
                break
            links, seen = [], set()
            for x in e["items"]:
                label = x.get("source_name") or "link"
                if label in seen:
                    continue
                seen.add(label)
                links.append(f"<{x['url']}|{esc(label)}>")
            prefix = (marker + " ") if e["northeastern"] else ""
            update = "Update: " if e["is_update"] else ""
            lines.append(f"• {prefix}{update}{esc(short_tldr(e['tldr']))} {' · '.join(links[:5])}")
            shown += 1
        lines.append("")

    total = len(events)
    total_ventures = len({e["venture_name"] for e in events})
    footer = f"_{total} stor{'ies' if total != 1 else 'y'} across {total_ventures} venture{'s' if total_ventures != 1 else ''}."
    if held_for_review:
        footer += f" {held_for_review} item{'s' if held_for_review != 1 else ''} held for review."
    footer += "_"
    lines.append(footer)
    if total > shown:
        more = f"Showing the top {shown}."
        lines.append(f"_{more} Full list: <{sheet_link}|Google Sheet>_" if sheet_link else f"_{more}_")
    return "\n".join(lines)


def post(text: str, test_channel: bool = False) -> None:
    url = env("SLACK_TEST_WEBHOOK_URL" if test_channel else "SLACK_WEBHOOK_URL")
    if not url:
        raise RuntimeError("No Slack webhook set for the " + ("test" if test_channel else "marketing") + " channel")
    r = httpx.post(url, json={"text": text, "unfurl_links": False, "unfurl_media": False}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Slack refused the message (HTTP {r.status_code})")


def post_error_notice(summary: str) -> None:
    """If a run fails, tell the TEST channel only (never the marketing channel)."""
    url = env("SLACK_TEST_WEBHOOK_URL")
    if url:
        try:
            httpx.post(url, json={"text": f":warning: Venture News agent problem: {esc(summary)}"}, timeout=30)
        except httpx.HTTPError:
            pass
