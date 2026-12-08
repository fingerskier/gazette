"""Polite fetching: spacing, cooldowns, conditional GET, robots.txt; open-journal searches."""

from __future__ import annotations

import httpx
import pytest

from gazette import config as cfg
from gazette import extract, search, sources
from gazette.models import Item
from gazette.polite import HostCoolingDown, PoliteTransport


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(round(s, 3))
        self.t += s


def client_for(handler, tmp_path=None, clock=None, **kw) -> tuple[httpx.Client, PoliteTransport]:
    clock = clock or Clock()
    transport = PoliteTransport(httpx.MockTransport(handler), tmp_path, clock=clock.now, sleep=clock.sleep,
                                wall=clock.now, **kw)
    return sources.make_client(transport), transport


def test_requests_to_one_host_are_spaced_but_hosts_are_independent():
    clock = Clock()
    client, _ = client_for(lambda r: httpx.Response(200, text="ok"), clock=clock, interval=1.0,
                           host_intervals={"slow.test": 3.0})
    client.get("https://a.test/1")
    client.get("https://a.test/2")
    client.get("https://b.test/1")  # another host: no wait
    client.get("https://slow.test/1")
    client.get("https://slow.test/2")
    assert clock.slept == [1.0, 3.0]


def test_429_cools_the_host_down_for_retry_after_and_persists(tmp_path):
    calls: list[str] = []

    def h(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "busy.test":
            return httpx.Response(429, headers={"retry-after": "120"})
        return httpx.Response(200, text="ok")
    clock = Clock()
    client, _ = client_for(h, tmp_path, clock)
    assert client.get("https://busy.test/feed").status_code == 429
    with pytest.raises(HostCoolingDown, match="busy.test asked us to back off"):
        client.get("https://busy.test/other")
    assert len(calls) == 1  # the second request was never sent
    assert client.get("https://fine.test/").status_code == 200

    # A new run (new transport) reads the cooldown from the state directory...
    client2, _ = client_for(h, tmp_path, clock)
    with pytest.raises(HostCoolingDown):
        client2.get("https://busy.test/feed")
    # ...and asks again once it has passed.
    clock.t += 121
    assert client2.get("https://busy.test/feed").status_code == 429


def test_bot_walls_cool_down_but_a_paywalled_article_does_not(tmp_path):
    def h(request: httpx.Request) -> httpx.Response:
        if request.url.host == "waf.test":
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="Just a moment...")
        if request.url.host == "api.test":
            return httpx.Response(403, json={"code": "rest_forbidden"})
        return httpx.Response(403, text="<html>Subscribe to keep reading</html>")
    client, transport = client_for(h, tmp_path)
    client.get("https://waf.test/story")
    client.get("https://api.test/wp-json/wp/v2/search?search=x")
    client.get("https://paper.test/2026/12/story")
    assert transport.cooldowns.until("waf.test") and transport.cooldowns.until("api.test")
    assert transport.cooldowns.until("paper.test") is None
    assert client.get("https://paper.test/2026/12/another").status_code == 403  # still asked


def test_unchanged_feed_is_a_304_served_from_cache(tmp_path):
    seen: list[dict] = []
    feed = "<rss><channel><title>T</title></channel></rss>"

    def h(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, text=feed, headers={"content-type": "application/rss+xml", "etag": '"v1"'})
    client, _ = client_for(h, tmp_path)
    first = client.get("https://feeds.test/rss")
    second = client.get("https://feeds.test/rss")
    assert first.text == second.text == feed and second.status_code == 200
    assert "if-none-match" not in seen[0] and seen[1]["if-none-match"] == '"v1"'
    assert second.headers["x-gazette-cache"] == "not-modified"


def test_extraction_obeys_robots_txt():
    robots = {  # a group naming gazette replaces the * group (RFC 9309)
        "generic.test": "User-agent: *\nDisallow: /private/\n",
        "named.test": "User-agent: *\nDisallow: /private/\n\nUser-agent: gazette\nDisallow: /members/\n",
    }
    page = "<html><body><article><p>" + "Readable public article text. " * 20 + "</p></article></body></html>"

    def h(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=robots[request.url.host])
        return httpx.Response(200, text=page, headers={"content-type": "text/html"})
    client = sources.make_client(httpx.MockTransport(h))
    items = [Item("s", f"https://{host}/{p}/story", "t", "", "Site", None)
             for host in robots for p in ("news", "private", "members")]
    failures = extract.extract_texts(items, client, 10)
    assert set(failures) == {"https://generic.test/private/story", "https://named.test/members/story"}
    assert all("robots.txt" in why for why in failures.values())
    assert items[0].text.startswith("Readable public article text")


DOAJ = {"results": [{"bibjson": {
    "title": "Measles outbreak response in Bangladesh", "abstract": "Measles returned in 2026.",
    "year": "2026", "journal": {"title": "PLoS ONE"},
    "link": [{"type": "fulltext", "url": "https://doi.org/10.1371/journal.pone.1"}]}}]}
ARXIV = """<?xml version='1.0' encoding='UTF-8'?><feed xmlns="http://www.w3.org/2005/Atom"
 xmlns:arxiv="http://arxiv.org/schemas/atom"><entry><id>http://arxiv.org/abs/2404.01023v1</id>
 <title>Evaluating LLM agents</title><summary>We evaluate agents.</summary>
 <published>2024-04-01T10:06:04Z</published><link href="https://arxiv.org/abs/2404.01023v1" rel="alternate"/>
 <arxiv:primary_category term="cs.SE"/></entry></feed>"""


def test_open_journal_searches():
    asked: list[str] = []

    def h(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.host == "doaj.org":
            return httpx.Response(200, json=DOAJ)
        if "AND" in request.url.params.get("search_query", ""):
            return httpx.Response(200, text="<feed xmlns='http://www.w3.org/2005/Atom'></feed>")
        return httpx.Response(200, text=ARXIV)
    client = sources.make_client(httpx.MockTransport(h))
    found = cfg.parse_sources({"sources": [{"id": "doaj", "kind": "doaj"}, {"id": "arxiv", "kind": "arxiv"}]})
    items, errors = search.run("measles: outbreak (2026)", [], client, 5, sources=found)
    assert errors == {}
    by = {i.source_id: i for i in items}
    assert by["doaj"].publisher == "PLoS ONE" and by["doaj"].kind == "research"
    assert "/api/search/articles/measles%20%20outbreak%20%202026" in asked[0] or "measles" in asked[0]
    assert by["arxiv"].publisher == "arXiv cs.SE" and by["arxiv"].url.startswith("https://arxiv.org/abs/")
    arxiv_queries = [httpx.URL(u).params["search_query"] for u in asked if "arxiv" in u]
    assert arxiv_queries == ["all:outbreak AND all:measles AND all:2026", "all:outbreak OR all:measles OR all:2026"]
