"""Fetch article pages and extract readable text (no paywall circumvention)."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import warnings

import httpx

with warnings.catch_warnings():  # trafilatura's urllib3 import warns about optional SOCKS support
    warnings.simplefilter("ignore")
    import trafilatura

from .models import Item

ROBOTS_AGENT = "gazette"  # the product token in USER_AGENT, as robots.txt rules name it

MAX_CHARS = 20000
SKIP_HOSTS = {"news.google.com", "news.ycombinator.com", "en.wikipedia.org"}


def extractable(item: Item) -> bool:
    host = urlsplit(item.url).netloc.lower()
    return not item.text and item.kind in ("news", "primary") and host not in SKIP_HOSTS


class RobotsDisallowed(RuntimeError):
    pass


class Robots:
    """robots.txt per host, fetched once per run through the (polite) client."""

    def __init__(self, client: httpx.Client):
        self.client = client
        self.rules: dict[str, RobotFileParser | bool] = {}
        self.lock = threading.Lock()

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        with self.lock:
            rules = self.rules.get(origin)
            if rules is None:
                rules = self._fetch(origin)
                self.rules[origin] = rules
        if isinstance(rules, bool):
            return rules
        return rules.can_fetch(ROBOTS_AGENT, url)

    def _fetch(self, origin: str) -> RobotFileParser | bool:
        try:
            resp = self.client.get(origin + "/robots.txt")
        except httpx.HTTPError:
            return False  # unreachable or cooling down: do not fetch pages either
        if resp.status_code >= 500:
            return False  # RFC 9309: a server error means assume complete disallow
        if resp.status_code >= 400:
            return True  # no robots.txt: no restrictions
        parser = RobotFileParser()
        parser.parse(resp.text.splitlines())
        return parser


def extract_one(item: Item, client: httpx.Client, robots: Robots | None = None) -> str:
    if robots is not None and not robots.allowed(item.url):
        raise RobotsDisallowed("robots.txt disallows fetching this page")
    resp = client.get(item.url)
    resp.raise_for_status()
    if "html" not in resp.headers.get("content-type", "html"):
        return ""
    text = trafilatura.extract(resp.text, url=str(resp.url), include_comments=False,
                               include_tables=False, favor_precision=True) or ""
    return text[:MAX_CHARS]


def extract_texts(items: list[Item], client: httpx.Client, limit: int, workers: int = 6) -> dict[str, str]:
    """Fill item.text for up to `limit` extractable items, in order. Returns failures by URL."""
    targets = [i for i in items if extractable(i)][:limit]
    failures: dict[str, str] = {}
    robots = Robots(client)

    def run(item: Item):
        try:
            return item, extract_one(item, client, robots)
        except Exception as exc:  # noqa: BLE001 - paywalls, 403s and timeouts are routine
            return item, exc

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for item, result in pool.map(run, targets):
            if isinstance(result, Exception):
                failures[item.url] = f"{type(result).__name__}: {result}"[:200]
            elif result:
                item.text = result
    return failures
