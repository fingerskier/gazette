"""Fetch article pages and extract readable text (no paywall circumvention)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import warnings

import httpx

with warnings.catch_warnings():  # trafilatura's urllib3 import warns about optional SOCKS support
    warnings.simplefilter("ignore")
    import trafilatura

from .models import Item

MAX_CHARS = 20000
SKIP_HOSTS = {"news.google.com", "news.ycombinator.com", "en.wikipedia.org"}


def extractable(item: Item) -> bool:
    host = urlsplit(item.url).netloc.lower()
    return not item.text and item.kind in ("news", "primary") and host not in SKIP_HOSTS


def extract_one(item: Item, client: httpx.Client) -> str:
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

    def run(item: Item):
        try:
            return item, extract_one(item, client)
        except Exception as exc:  # noqa: BLE001 - paywalls, 403s and timeouts are routine
            return item, exc

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for item, result in pool.map(run, targets):
            if isinstance(result, Exception):
                failures[item.url] = f"{type(result).__name__}: {result}"[:200]
            elif result:
                item.text = result
    return failures
