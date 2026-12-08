"""Polite HTTP: how gazette avoids hammering, and getting blocked by, the sites it reads.

Every request gazette sends to the web goes through PoliteTransport:

* one request at a time per host, with a minimum gap between requests (1s by default,
  longer for hosts that ask for it, e.g. arXiv);
* hosts that push back are left alone for a while: a 429 or 503 (for as long as
  Retry-After says, else an hour), a bot challenge, or a 403 from an API endpoint. Requests
  to a cooling host are not sent at all; they fail fast with HostCoolingDown. Cooldowns are
  kept in the state directory so the next run respects them too;
* feeds are fetched with conditional GET (ETag / Last-Modified): an unchanged feed costs
  the site a 304 and gazette reuses its cached copy.

A paywall 403 on one article is routine and does not cool a host down.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

DEFAULT_INTERVAL = 1.0  # seconds between requests to one host
HOST_INTERVALS = {
    "export.arxiv.org": 3.0,  # arXiv asks for no more than one request every 3 seconds
    "news.google.com": 2.0,
    "doaj.org": 1.0,
    "api.openalex.org": 0.2,  # an API built for volume; requests are budgeted, not spaced
    "en.wikipedia.org": 0.2,
}
COOLDOWN_429 = 3600.0
COOLDOWN_BLOCKED = 12 * 3600.0
MAX_COOLDOWN = 24 * 3600.0
CACHE_TYPES = ("xml", "rss", "atom")  # conditional GET for feeds
CACHE_MAX_BYTES = 3_000_000


class HostCoolingDown(httpx.TransportError):
    """A request was not sent because the host recently asked us to back off."""


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        try:
            return parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError):
            return None


def blocked(request: httpx.Request, response: httpx.Response) -> str | None:
    """Why this response means "stop asking for a while", or None when it does not."""
    status = response.status_code
    if status in (429, 503):
        return f"HTTP {status}"
    if status == 403:
        if response.headers.get("cf-mitigated") == "challenge":
            return "bot challenge"
        if any(p in request.url.path for p in ("/wp-json/", "/api/", "/feed", "/rss")) or \
                request.url.path.endswith((".xml", ".rss")):
            return "HTTP 403 on an API or feed"  # the site has blocked automated access
        try:
            head = response.read()[:2000].decode("utf-8", "replace").lower()
        except Exception:  # noqa: BLE001 - streamed or undecodable body
            head = ""
        if "just a moment" in head or "captcha" in head or "access denied" in head:
            return "bot challenge"
    return None


class Cooldowns:
    """Hosts to leave alone until a time, shared across runs through a small JSON file."""

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time):
        self.path, self.clock = path, clock
        self.lock = threading.Lock()
        self.hosts: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if self.path and self.path.exists():
            try:
                self.hosts = json.loads(self.path.read_text())
            except (OSError, ValueError):
                self.hosts = {}

    def until(self, host: str) -> tuple[float, str] | None:
        entry = self.hosts.get(host)
        if entry and entry["until"] > self.clock():
            return entry["until"], entry["reason"]
        return None

    def add(self, host: str, seconds: float, reason: str) -> None:
        seconds = max(60.0, min(seconds, MAX_COOLDOWN))
        with self.lock:
            self._load()  # another gazette process may have written since we read
            now = self.clock()
            self.hosts = {h: e for h, e in self.hosts.items() if e["until"] > now}
            self.hosts[host] = {"until": now + seconds, "reason": reason}
            if self.path:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.hosts, indent=1))
                tmp.replace(self.path)


class FeedCache:
    """Validators and bodies of feeds, for conditional GET."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS feeds (url TEXT PRIMARY KEY, etag TEXT, modified TEXT, "
                       "content_type TEXT, body BLOB)")

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def get(self, url: str) -> tuple[str | None, str | None, str, bytes] | None:
        with self.lock, self._db() as db:
            return db.execute("SELECT etag, modified, content_type, body FROM feeds WHERE url = ?",
                              (url,)).fetchone()

    def put(self, url: str, etag: str | None, modified: str | None, content_type: str, body: bytes) -> None:
        with self.lock, self._db() as db:
            db.execute("INSERT OR REPLACE INTO feeds VALUES (?, ?, ?, ?, ?)", (url, etag, modified, content_type, body))


class PoliteTransport(httpx.BaseTransport):
    def __init__(
        self,
        inner: httpx.BaseTransport | None = None,
        state_dir: Path | None = None,
        *,
        interval: float = DEFAULT_INTERVAL,
        host_intervals: dict[str, float] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall: Callable[[], float] = time.time,
    ):
        self.inner = inner or httpx.HTTPTransport(retries=1)
        self.interval = interval
        self.host_intervals = HOST_INTERVALS if host_intervals is None else host_intervals
        self.clock, self.sleep = clock, sleep
        self.cooldowns = Cooldowns(state_dir / "cooldowns.json" if state_dir else None, wall)
        self.cache = FeedCache(state_dir / "http_cache.db") if state_dir else None
        self._locks: dict[str, threading.Lock] = {}
        self._last: dict[str, float] = {}
        self._guard = threading.Lock()

    def _host_lock(self, host: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(host, threading.Lock())

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        cooling = self.cooldowns.until(host)
        if cooling:
            when = time.strftime("%H:%M", time.localtime(cooling[0]))
            raise HostCoolingDown(f"{host} asked us to back off ({cooling[1]}); not asking again until {when}",
                                  request=request)

        url = str(request.url)
        cached = self.cache.get(url) if self.cache and request.method == "GET" else None
        if cached:
            etag, modified = cached[0], cached[1]
            if etag:
                request.headers["If-None-Match"] = etag
            if modified:
                request.headers["If-Modified-Since"] = modified

        with self._host_lock(host):
            gap = self.host_intervals.get(host, self.interval)
            wait = self._last.get(host, -1e9) + gap - self.clock()
            if wait > 0:
                self.sleep(wait)
            try:
                response = self.inner.handle_request(request)
            finally:
                self._last[host] = self.clock()

        if response.status_code == 304 and cached:
            response.close()
            return httpx.Response(200, headers={"content-type": cached[2], "x-gazette-cache": "not-modified"},
                                  content=cached[3], request=request)

        reason = blocked(request, response)
        if reason:
            pause = _retry_after(response.headers.get("retry-after"))
            if pause is None:
                pause = COOLDOWN_429 if response.status_code in (429, 503) else COOLDOWN_BLOCKED
            self.cooldowns.add(host, pause, reason)
            return response

        content_type = response.headers.get("content-type", "")
        if self.cache and request.method == "GET" and response.status_code == 200 and \
                any(t in content_type for t in CACHE_TYPES) and \
                (response.headers.get("etag") or response.headers.get("last-modified")):
            body = response.read()
            if len(body) <= CACHE_MAX_BYTES:
                self.cache.put(url, response.headers.get("etag"), response.headers.get("last-modified"),
                               content_type, body)
        return response

    def close(self) -> None:
        self.inner.close()
