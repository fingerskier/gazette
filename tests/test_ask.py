from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from gazette import config as cfg
from gazette.ask import ask, dedupe
from gazette.models import Item

from .conftest import NOW

ARTICLE = "<html><body><article><h1>{t}</h1>" + "".join(
    f"<p>Paragraph {n}: Harris County commissioners debated the flood control bond and drainage "
    f"projects in Houston, weighing costs, timelines and which neighborhoods flood first.</p>"
    for n in range(8)
) + "</article></body></html>"


def rss(entries: str) -> str:
    return f'<?xml version="1.0"?><rss version="2.0" xmlns:News="https://www.bing.com/news/search?q=&amp;format=rss"><channel><title>x</title>{entries}</channel></rss>'


BING = rss(
    "<item><title>Harris County weighs new flood bond for Houston drainage</title>"
    "<link>http://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;url=https%3a%2f%2fpub.test%2fbond</link>"
    "<description>Commissioners discussed a flood bond for drainage.</description>"
    "<pubDate>Mon, 07 Dec 2026 12:00:00 GMT</pubDate><News:Source>Pub Daily</News:Source></item>"
    "<item><title>Unrelated celebrity gossip</title>"
    "<link>http://www.bing.com/news/apiclick.aspx?url=https%3a%2f%2fpub.test%2fgossip</link>"
    "<description>Nothing to see.</description><pubDate>Mon, 07 Dec 2026 12:00:00 GMT</pubDate></item>"
)
GOOGLE = rss(
    "<item><title>Houston flood bond projects lag behind schedule - Second Wire</title>"
    "<link>https://news.google.com/rss/articles/CBMiABC?oc=5</link>"
    "<pubDate>Mon, 07 Dec 2026 10:00:00 GMT</pubDate>"
    '<source url="https://second.test">Second Wire</source></item>'
)
GOOGLE_PAGE = '<div data-n-a-sg="SIG" data-n-a-ts="1765000000"></div>'
GOOGLE_BATCH = ")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", json.dumps(["garturlres", "https://second.test/lag", 1])]])
WIKI = {"query": {"pages": {
    "1": {"index": 1, "title": "Harris County Flood Control District",
          "fullurl": "https://en.wikipedia.org/wiki/HCFCD",
          "extract": "The Harris County Flood Control District manages flood bond drainage projects."},
    "2": {"index": 2, "title": "Hurricane Katrina", "fullurl": "https://en.wikipedia.org/wiki/Katrina",
          "extract": "A hurricane that caused flooding in New Orleans."},
}}}
FEDREG = {"results": [{
    "title": "Flood Elevation Determinations; Harris County, Texas",
    "abstract": "Final flood elevation determinations for Houston drainage areas.",
    "html_url": "https://www.federalregister.gov/documents/2026/12/01/x/flood",
    "publication_date": "2026-12-01", "agencies": [{"name": "FEMA"}], "type": "Rule",
}]}
HN = {"hits": [{"objectID": "42", "title": "Houston flood bond data analysis", "points": 10,
                "num_comments": 4, "url": "https://blog.test/x", "created_at_i": 1765000000}]}


def handler(request: httpx.Request) -> httpx.Response:
    url = urlsplit(str(request.url))
    host, path = url.netloc, url.path
    if host == "www.bing.com":
        return httpx.Response(200, text=BING)
    if host == "news.google.com" and path == "/rss/search":
        return httpx.Response(200, text=GOOGLE)
    if host == "news.google.com" and path.startswith("/articles/"):
        return httpx.Response(200, text=GOOGLE_PAGE)
    if host == "news.google.com" and "batchexecute" in path:
        req = json.loads(parse_qs(request.content.decode())["f.req"][0])
        assert json.loads(req[0][0][1])[2] == "CBMiABC"
        return httpx.Response(200, text=GOOGLE_BATCH)
    if host == "en.wikipedia.org":
        return httpx.Response(200, json=WIKI)
    if host == "www.federalregister.gov" and path.startswith("/api"):
        return httpx.Response(200, json=FEDREG)
    if host == "hn.algolia.com":
        return httpx.Response(200, json=HN)
    if host in ("pub.test", "second.test", "www.federalregister.gov"):
        return httpx.Response(200, text=ARTICLE.format(t=path), headers={"content-type": "text/html"})
    return httpx.Response(404)


class ScriptedModel:
    name = "scripted"

    def __init__(self, *replies: dict):
        self.replies = [json.dumps(r) for r in replies]
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        return self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]


@pytest.fixture
def ask_home(home, tmp_path):
    (home / "profile.yaml").write_text(
        (home / "profile.yaml").read_text()
        + f"\narchive: {{path: '{tmp_path / 'kb' / 'News'}'}}\nsearch: {{followups: 1}}\n"
    )
    return home


def run_ask(home, **kw):
    from gazette.sources import make_client
    return ask(cfg.load(home), "Houston flood bond drainage", client=make_client(httpx.MockTransport(handler)),
               now=NOW, **kw)


def test_ask_extractive_end_to_end(ask_home, tmp_path):
    r = run_ask(ask_home, use_llm=False)

    urls = {i.url for i in r.items}
    assert "https://second.test/lag" in urls  # Google redirect resolved to the publisher
    assert not any("gossip" in u for u in urls)  # irrelevant result dropped
    assert "https://en.wikipedia.org/wiki/Katrina" not in urls  # off-topic background dropped
    assert "https://en.wikipedia.org/wiki/HCFCD" in urls
    assert all(i.text for i in r.items if i.kind == "news")  # article text extracted

    titles = [s.title for s in r.edition.sections]
    assert {"Official Records", "Background", "Discussion"} <= set(titles)
    assert r.edition.question == "Houston flood bond drainage"
    assert r.queries == ["Houston flood bond drainage"]  # no model, no follow-ups

    assert r.archived is not None
    raw = r.archived.read_text()
    assert raw.startswith("---\ntitle: \"Houston flood bond drainage\"\ntype: \"gazette-aggregate\"")
    assert "Paragraph 7: Harris County commissioners" in raw  # full text, not just summaries
    assert "- URL: <https://second.test/lag>" in raw
    assert raw.count("- URL: <") == len(r.items)  # every collected item, not only the reported ones
    index = (tmp_path / "kb" / "News" / "README.md").read_text()
    assert f"(./{r.archived.name})" in index
    html = next(p for p in r.written if p.suffix == ".html").read_text()
    assert "Report: Houston flood bond drainage" in html


def test_ask_with_model_follows_up_and_cites(ask_home):
    model = ScriptedModel(
        {"queries": ["Harris County flood control district budget"]},
        {"headline": "Houston's flood bond is behind schedule",
         "lede": {"text": "Projects lag.", "cites": [1]},
         "stories": [{"id": "S1", "headline": "Bond lags", "body": [{"text": "It lags.", "cites": [1, 77]}]}]},
    )
    r = run_ask(ask_home, model=model)
    assert r.queries == ["Houston flood bond drainage", "Harris County flood control district budget"]
    assert "reader's question: Houston flood bond drainage" in model.calls[-1][0]
    assert "Excerpt:" in model.calls[-1][1] and "Paragraph 0: Harris County" in model.calls[-1][1]  # extracted text reaches the writer
    assert r.edition.headline == "Houston's flood bond is behind schedule"
    first = r.edition.sections[0].stories[0].body[0]
    assert first.cites == [r.edition.lede.cites[0]]  # the fabricated [77] was dropped


def test_ask_no_save(ask_home):
    assert run_ask(ask_home, use_llm=False, save=False).archived is None


def test_dedupe_prefers_richer_copy():
    a = Item(source_id="g", url="https://news.google.com/rss/articles/x", title="Same Story",
             summary="", publisher="Pub", published=None)
    b = Item(source_id="b", url="https://pub.test/same", title="Same story!", summary="More text here",
             publisher="pub", published=None)
    assert dedupe([a, b]) == [b]


def test_google_rate_limit_is_reported_not_fatal(ask_home):
    from gazette.sources import make_client

    def limited(request: httpx.Request) -> httpx.Response:
        if request.url.host == "news.google.com" and request.url.path.startswith("/articles/"):
            return httpx.Response(429, text="sorry")
        return handler(request)

    r = ask(cfg.load(ask_home), "Houston flood bond drainage", use_llm=False, save=False,
            client=make_client(httpx.MockTransport(limited)), now=NOW)
    assert any("could not be resolved" in n for n in r.edition.notes)
    assert any(i.url.startswith("https://news.google.com/") for i in r.items)
