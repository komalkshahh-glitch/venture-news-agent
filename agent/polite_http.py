"""A web client that waits between requests and respects robots.txt.

Komal's rule: no more than one search or page visit every 30 seconds
(config.yaml -> run.seconds_between_searches). Every outside website the agent
visits goes through here. Google Sheets, Slack and Claude do not.
"""
from __future__ import annotations

import time
import urllib.robotparser
from urllib.parse import urlsplit

import httpx

from agent.config import cfg

USER_AGENT = "Mozilla/5.0 (compatible; VentureNewsDigest/1.0)"
ROBOTS_AGENT = "VentureNewsDigest"


class PoliteClient:
    def __init__(self, seconds_between: float | None = None, user_agent: str = USER_AGENT):
        if seconds_between is None:
            seconds_between = float(cfg()["run"]["seconds_between_searches"])
        self.gap = seconds_between
        self._last = 0.0
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self.requests_made = 0
        self.client = httpx.Client(headers={"User-Agent": user_agent}, timeout=30,
                                   follow_redirects=True)

    def _wait(self) -> None:
        delay = self._last + self.gap - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._last = time.monotonic()

    def allowed(self, url: str) -> bool:
        """robots.txt check, once per site per run (it also waits its 30-second turn)."""
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        if base not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            self._wait()
            self.requests_made += 1
            try:
                r = self.client.get(base + "/robots.txt", timeout=15)
                if r.status_code >= 400:
                    rp = None  # no robots.txt = allowed
                else:
                    rp.parse(r.text.splitlines())
            except httpx.HTTPError:
                rp = None
            self._robots[base] = rp
        rp = self._robots[base]
        return True if rp is None else rp.can_fetch(ROBOTS_AGENT, url)

    def get(self, url: str, *, params: dict | None = None, check_robots: bool = False,
            retries: int = 2, **kw) -> httpx.Response | None:
        """GET with spacing and a couple of retries. Returns None if it never worked."""
        if check_robots and not self.allowed(url):
            return None
        for attempt in range(retries + 1):
            self._wait()
            self.requests_made += 1
            try:
                r = self.client.get(url, params=params, **kw)
            except httpx.HTTPError:
                r = None
            if r is not None and r.status_code < 500 and r.status_code != 429:
                return r
            # Server busy or error: wait a bit longer before the retry
            time.sleep(10 * (attempt + 1))
        return r

    def post_json(self, url: str, payload: dict, headers: dict | None = None,
                  retries: int = 2) -> httpx.Response | None:
        for attempt in range(retries + 1):
            self._wait()
            self.requests_made += 1
            try:
                r = self.client.post(url, json=payload, headers=headers)
            except httpx.HTTPError:
                r = None
            if r is not None and r.status_code < 500 and r.status_code != 429:
                return r
            time.sleep(10 * (attempt + 1))
        return r
