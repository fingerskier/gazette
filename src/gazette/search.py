"""Search providers for ask mode. Each turns a query into Items.

All providers here are free and keyless. Keyed providers (Brave, Tavily, SearXNG,
...) can be added the same way and referenced from profile.yaml.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import feedparser
import httpx

from .config import Source
from .models import Item, item_id
from .sources import struct_time, clean_text, fetch_federal_register
from .store import Store

Provider = Callable[[str, httpx.Client, int], list[Item]]


def bing_news(query: str, client: httpx.Client, limit: int) -> list[Item]:
    resp = client.get("https://www.bing.com/news/search",
                      params={"q": query, "format": "rss", "count": str(limit)})
    resp.raise_for_status()
    items = []
    for e in feedparser.parse(resp.content).entries[:limit]:
        link = e.get("link", "")
        real = parse_qs(urlsplit(link).query).get("url", [link])[0]  # unwrap apiclick redirect
        items.append(Item(
            source_id="search:bing_news", url=real, title=clean_text(e.get("title"), 300),
            summary=clean_text(e.get("summary")),
            publisher=e.get("news_source") or urlsplit(real).netloc.removeprefix("www."),
            published=struct_time(e.get("published_parsed")),
        ))
    return items


def google_news(query: str, client: httpx.Client, limit: int) -> list[Item]:
    resp = client.get("https://news.google.com/rss/search",
                      params={"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    resp.raise_for_status()
    items = []
    for e in feedparser.parse(resp.content).entries[:limit]:
        publisher = (e.get("source") or {}).get("title") or "Google News"
        title = clean_text(e.get("title"), 300)
        if title.endswith(f" - {publisher}"):
            title = title[: -len(publisher) - 3]
        items.append(Item(
            source_id="search:google_news", url=e.get("link", ""), title=title,
            summary="",  # Google News RSS carries no summary text
            publisher=publisher, published=struct_time(e.get("published_parsed")),
        ))
    return items


def wikipedia(query: str, client: httpx.Client, limit: int) -> list[Item]:
    resp = client.get("https://en.wikipedia.org/w/api.php", params={
        "action": "query", "format": "json", "generator": "search", "gsrsearch": query,
        "gsrlimit": str(min(limit, 3)), "prop": "extracts|info", "exintro": "1",
        "explaintext": "1", "inprop": "url",
    })
    resp.raise_for_status()
    pages = sorted((resp.json().get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    return [
        Item(source_id="search:wikipedia", url=p["fullurl"], title=p["title"],
             summary=clean_text(p.get("extract"), 900), publisher="Wikipedia",
             published=None, kind="reference", text=p.get("extract", ""))
        for p in pages if p.get("fullurl")
    ]


def federal_register(query: str, client: httpx.Client, limit: int) -> list[Item]:
    src = Source(id="search:federal_register", kind="federal_register", name="Federal Register",
                 params={"term": query, "per_page": min(limit, 20), "order": "relevance"})
    return fetch_federal_register(src, client)


def hacker_news(query: str, client: httpx.Client, limit: int) -> list[Item]:
    resp = client.get("https://hn.algolia.com/api/v1/search",
                      params={"query": query, "tags": "story", "hitsPerPage": str(min(limit, 10))})
    resp.raise_for_status()
    items = []
    for hit in resp.json().get("hits", []):
        discussion = f"https://news.ycombinator.com/item?id={hit['objectID']}"
        items.append(Item(
            source_id="search:hacker_news", url=discussion,
            title=clean_text(hit.get("title"), 300),
            summary=f"{hit.get('points', 0)} points, {hit.get('num_comments', 0)} comments. "
                    f"Links to {hit.get('url') or 'a text post'}.",
            publisher="Hacker News",
            published=datetime.fromtimestamp(hit["created_at_i"], UTC) if hit.get("created_at_i") else None,
            kind="community",
        ))
    return items


GOOGLE_BATCH = "https://news.google.com/_/DotsSplashUi/data/batchexecute"


def resolve_google_news(url: str, client: httpx.Client) -> str:
    """Google News RSS links are opaque redirects; ask Google for the publisher URL.

    Uses the same request the Google News web page makes. Returns the input on failure.
    """
    article_id = urlsplit(url).path.rstrip("/").split("/")[-1]
    page = client.get(f"https://news.google.com/articles/{article_id}")
    if page.status_code == 429 or "/sorry/" in str(page.url):
        raise RateLimited("Google News is rate limiting link resolution")
    sig = re.search(r'data-n-a-sg="([^"]+)"', page.text)
    ts = re.search(r'data-n-a-ts="([^"]+)"', page.text)
    if not (sig and ts):
        return url
    inner = ["garturlreq", [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None,
                             None, None, None, 0, 1], "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
             article_id, int(ts.group(1)), sig.group(1)]
    payload = json.dumps([[["Fbv4je", json.dumps(inner), None, "generic"]]])
    resp = client.post(GOOGLE_BATCH, data={"f.req": payload})
    resp.raise_for_status()
    data = json.loads(resp.text.split("\n\n", 1)[-1])
    resolved = json.loads(data[0][2])[1]
    return resolved if isinstance(resolved, str) and resolved.startswith("http") else url


class RateLimited(RuntimeError):
    pass


def resolve_links(items: list[Item], client: httpx.Client, limit: int, workers: int = 3) -> tuple[int, int]:
    """Replace Google News redirect links with publisher URLs for up to `limit` items.

    Returns (resolved, unresolved). Stops early once Google starts rate limiting.
    """
    targets = [i for i in items if urlsplit(i.url).netloc == "news.google.com"][:limit]
    blocked = False

    def run(item: Item):
        nonlocal blocked
        if blocked:
            return item, item.url
        try:
            return item, resolve_google_news(item.url, client)
        except RateLimited:
            blocked = True
            return item, item.url
        except Exception:  # noqa: BLE001 - keep the redirect link; it still works in a browser
            return item, item.url

    resolved = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for item, url in pool.map(run, targets):
            if url != item.url:
                item.url, item.id = url, item_id(url)
                resolved += 1
    return resolved, len(targets) - resolved


PROVIDERS: dict[str, Provider] = {
    "bing_news": bing_news,
    "google_news": google_news,
    "wikipedia": wikipedia,
    "federal_register": federal_register,
    "hacker_news": hacker_news,
}

_TERM = re.compile(r'"([^"]+)"|(\S+)')


def store_search(db: Path, query: str, limit: int) -> list[Item]:
    """Search what the engine already collected from your configured (incl. private) sources."""
    terms = [a or b for a, b in _TERM.findall(query)]
    terms = [t for t in terms if len(t) > 2 and t.lower() not in {"the", "and", "for", "with"}]
    store = Store(db)
    try:
        return store.search(terms, limit)
    finally:
        store.close()


def run(
    query: str, providers: list[str], client: httpx.Client, limit: int, db: Path | None = None
) -> tuple[list[Item], dict[str, str]]:
    """Run one query across providers concurrently. Failures are reported, never fatal."""
    items: list[Item] = []
    errors: dict[str, str] = {}

    def call(name: str):
        try:
            if name == "store":
                return name, store_search(db, query, limit) if db else []
            return name, PROVIDERS[name](query, client, limit)
        except Exception as exc:  # noqa: BLE001
            return name, exc

    with ThreadPoolExecutor(max_workers=len(providers) or 1) as pool:
        for name, result in pool.map(call, providers):
            if isinstance(result, Exception):
                errors[name] = f"{type(result).__name__}: {result}"
            else:
                items.extend(result)
    return items, errors
