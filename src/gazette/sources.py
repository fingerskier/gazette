"""Source adapters. Each adapter turns one configured Source into Items.

Adapters receive an httpx.Client so tests can inject a mock transport.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

import feedparser
import httpx

from . import credentials
from .config import Source
from .models import Item

USER_AGENT = "gazette/0.1 (+https://github.com/fingerskier/gazette)"
Adapter = Callable[[Source, httpx.Client], list[Item]]

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


_TRAILERS = re.compile(r"\s*(continue reading|read more|read the full story)\s*(\.{3}|…)?\s*$", re.I)


def clean_text(raw: str | None, limit: int = 600) -> str:
    text = html.unescape(_TAG.sub(" ", raw or ""))
    text = _TRAILERS.sub("", _WS.sub(" ", text).strip())
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text


def publisher_of(source: Source, url: str) -> str:
    if source.name:
        return source.name
    return urlsplit(url).netloc.lower().removeprefix("www.")


def struct_time(value) -> datetime | None:
    if not value:
        return None
    return datetime(*value[:6], tzinfo=UTC)


def _request(source: Source, client: httpx.Client, url: str, method: str = "GET", **kw) -> httpx.Response:
    secret = credentials.resolve(source.secret)
    headers = {k: credentials.fill(v, secret) for k, v in source.headers.items()}
    headers.update(kw.pop("headers", {}))
    try:
        resp = client.request(method, credentials.fill(url, secret), headers=headers, **kw)
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if not secret:
            raise
        # The message quotes the URL, which may carry the key: never let it reach a report.
        raise httpx.HTTPStatusError(credentials.redact(str(exc), secret), request=exc.request,
                                    response=exc.response) from None
    except httpx.HTTPError as exc:
        if not secret:
            raise
        raise type(exc)(credentials.redact(str(exc), secret)) from None
    return resp


def fetch_rss(source: Source, client: httpx.Client) -> list[Item]:
    resp = _request(source, client, source.url)
    feed = feedparser.parse(resp.content)
    if feed.bozo and not feed.entries:
        raise ValueError(f"unparseable feed: {feed.bozo_exception}")
    feed_title = clean_text(feed.feed.get("title", ""), 80)
    items = []
    for entry in feed.entries:
        link = entry.get("link")
        title = clean_text(entry.get("title"), 300)
        if not link or not title:
            continue
        summary = clean_text(entry.get("summary") or entry.get("description"))
        published = struct_time(entry.get("published_parsed") or entry.get("updated_parsed"))
        items.append(Item(
            source_id=source.id,
            url=link,
            title=title,
            summary=summary,
            publisher=source.name or feed_title or publisher_of(source, link),
            published=published,
            kind=source.item_kind,
            private=source.private,
        ))
    return items


FEDREG_API = "https://www.federalregister.gov/api/v1/documents.json"


def fetch_federal_register(source: Source, client: httpx.Client) -> list[Item]:
    """Federal Register documents (rules, proposed rules, notices, presidential docs).

    params: term, agencies (list of slugs), types (RULE, PRORULE, NOTICE, PRESDOCU), per_page
    """
    p = source.params
    query: list[tuple[str, str]] = [
        ("order", str(p.get("order", "newest"))),
        ("per_page", str(p.get("per_page", 20))),
        ("fields[]", "title"), ("fields[]", "abstract"), ("fields[]", "html_url"),
        ("fields[]", "publication_date"), ("fields[]", "agencies"), ("fields[]", "type"),
    ]
    if p.get("term"):
        query.append(("conditions[term]", str(p["term"])))
    for agency in p.get("agencies", []):
        query.append(("conditions[agencies][]", agency))
    for t in p.get("types", []):
        query.append(("conditions[type][]", t))
    resp = _request(source, client, source.url or FEDREG_API, params=query)
    items = []
    for doc in resp.json().get("results", []):
        agencies = ", ".join(a.get("name", "") for a in doc.get("agencies") or [] if a.get("name"))
        published = None
        if doc.get("publication_date"):
            published = datetime.fromisoformat(doc["publication_date"]).replace(tzinfo=UTC)
        summary = clean_text(doc.get("abstract"))
        if agencies:
            summary = f"{doc.get('type', 'Document')} — {agencies}. {summary}".strip()
        items.append(Item(
            source_id=source.id,
            url=doc["html_url"],
            title=clean_text(doc.get("title"), 300),
            summary=summary,
            publisher=source.name or "Federal Register",
            published=published,
            kind="primary",
            private=source.private,
        ))
    return items


ADAPTERS: dict[str, Adapter] = {
    "rss": fetch_rss,
    "federal_register": fetch_federal_register,
}


def make_client(transport: httpx.BaseTransport | None = None, state_dir: Path | None = None) -> httpx.Client:
    """An HTTP client for reading the web.

    Without an explicit transport (tests pass one), requests go through PoliteTransport:
    per-host spacing, cooldowns for hosts that push back, and conditional GET for feeds,
    with cooldowns and the feed cache kept in `state_dir` when given.
    """
    if transport is None:
        from .polite import PoliteTransport
        transport = PoliteTransport(state_dir=state_dir)
    return httpx.Client(
        headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
        timeout=httpx.Timeout(20.0),
        follow_redirects=True,
        transport=transport,
    )


def fetch_all(
    sources: list[Source], client: httpx.Client, workers: int = 16
) -> tuple[list[Item], dict[str, str]]:
    """Fetch every enabled source concurrently. Failures are reported, never fatal."""
    items: list[Item] = []
    errors: dict[str, str] = {}

    def run(src: Source) -> tuple[Source, list[Item] | Exception]:
        try:
            return src, ADAPTERS[src.kind](src, client)
        except Exception as exc:  # noqa: BLE001 - one bad source must not sink the edition
            return src, exc

    enabled = [s for s in sources if s.enabled and s.kind in ADAPTERS]  # search kinds are never polled
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for src, result in pool.map(run, enabled):
            if isinstance(result, Exception):
                errors[src.id] = f"{type(result).__name__}: {result}"
            else:
                items.extend(result)
    return items, errors


_LINK_TAG = re.compile(r"<link[^>]+>", re.I)


class DiscoveryError(ValueError):
    pass


def discover_feed(url: str, client: httpx.Client) -> str:
    """If url is an HTML page, return the first RSS/Atom feed it advertises; else url itself."""
    resp = client.get(url)
    resp.raise_for_status()
    if "html" not in resp.headers.get("content-type", ""):
        return str(resp.url)
    for tag in _LINK_TAG.findall(resp.text):
        low = tag.lower()
        if "alternate" in low and ("rss+xml" in low or "atom+xml" in low):
            href = re.search(r'href=["\']([^"\']+)', tag, re.I)
            if href:
                return urljoin(str(resp.url), html.unescape(href.group(1)))
    # Many sites serve a feed at a conventional path without advertising it.
    for path in COMMON_FEED_PATHS:
        candidate = urljoin(str(resp.url), path)
        try:
            r = client.get(candidate)
        except httpx.HTTPError:
            continue
        if r.status_code == 200 and feedparser.parse(r.content).entries:
            return str(r.url)
    raise DiscoveryError(f"no RSS/Atom feed found at {url}")


COMMON_FEED_PATHS = ("/feed/", "/rss", "/rss.xml", "/feed.xml", "/index.xml", "/atom.xml", "/feeds/posts/default")
