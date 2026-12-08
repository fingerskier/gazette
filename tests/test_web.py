from __future__ import annotations

import httpx
import pytest
from starlette.testclient import TestClient

from gazette import config as cfg
from gazette.settings import Editor
from gazette.sources import make_client
from gazette.web import create_app

from .conftest import FakeModel, handler

W = {"X-Gazette": "1"}

SITE = '<html><head><link rel="alternate" type="application/rss+xml" href="/rss"></head></html>'


def site_handler(request: httpx.Request) -> httpx.Response:
    if str(request.url) == "https://alpha.test/":
        return httpx.Response(200, text=SITE, headers={"content-type": "text/html"})
    return handler(request)


@pytest.fixture
def client(home):
    app = create_app(home, client=make_client(httpx.MockTransport(site_handler)),
                     model_factory=lambda llm, notes: FakeModel("Hello, editor."),
                     allowed_hosts=["testserver"])
    return TestClient(app)


def test_state_draws_from_config_and_store(client, home):
    client.post("/api/fetch", headers=W)
    s = client.get("/api/state").json()
    assert [x["id"] for x in s["sources"]] == ["alpha", "beta", "tech", "fedreg", "broken"]
    by_id = {x["id"]: x for x in s["sources"]}
    assert by_id["alpha"]["health"]["ok"] and by_id["alpha"]["health"]["items"] == 2
    assert not by_id["broken"]["health"]["ok"] and "404" in by_id["broken"]["health"]["error"]
    assert len(by_id["alpha"]["daily"]) == 14 and sum(by_id["alpha"]["daily"]) >= 1
    tech = next(x for x in s["sectors"] if x["name"] == "Technology")
    assert tech["keyword_hits"]["AI"] >= 1
    assert s["editions"][0]["name"] == "morning"


def test_writes_need_the_header_and_a_local_host(home):
    app = create_app(home, client=make_client(httpx.MockTransport(site_handler)))
    local = TestClient(app, base_url="http://127.0.0.1:8765")
    assert local.patch("/api/sources/alpha", json={"enabled": False}).status_code == 403
    assert local.patch("/api/sources/alpha", json={"enabled": False}, headers=W).status_code == 200
    rebind = TestClient(app, base_url="http://evil.example:8765")
    assert rebind.get("/api/state").status_code == 400


def test_discover_and_add_source(client, home):
    found = client.post("/api/discover", json={"url": "alpha.test/"}, headers=W).json()
    assert found["feed_url"] == "https://alpha.test/rss"
    assert found["title"] == "Alpha News" and found["count"] == 2
    assert found["suggested_id"] == "alpha-2"  # "alpha" is taken

    r = client.post("/api/sources", headers=W, json={
        "id": "alpha-2", "url": found["feed_url"], "name": "Alpha again", "tags": ["tech"]})
    assert r.status_code == 200
    src = cfg.load(home).source("alpha-2")
    assert src.tags == ["tech"] and src.item_kind == "news" and src.enabled


def test_private_source_takes_a_reference_not_a_secret(client, home):
    bad = client.post("/api/sources", headers=W, json={
        "id": "letter", "url": "https://x.test/feed?t={secret}", "secret": "hunter2"})
    assert bad.status_code == 400 and "reference" in bad.json()["error"]
    ok = client.post("/api/sources", headers=W, json={
        "id": "letter", "url": "https://x.test/feed?t={secret}", "secret": "env:LETTER_TOKEN"})
    assert ok.status_code == 200
    assert cfg.load(home).source("letter").private


def test_edit_keeps_comments_and_formatting(home):
    path = home / "sources.yaml"
    path.write_text("# my sources\nsources:\n  # the wires\n" + path.read_text().split("sources:\n", 1)[1])
    ed = Editor(home)
    ed.update_source("beta", {"enabled": False, "tags": ["general", "tech"]})
    ed.save()
    text = path.read_text()
    assert text.startswith("# my sources\nsources:\n  # the wires\n")
    assert '  - {id: alpha, kind: rss, url: "https://alpha.test/rss", tags: [general]}\n' in text
    assert "  - {id: beta, kind: rss, url: \"https://beta.test/feed\", tags: [general, tech], enabled: false}\n" in text

    before = (home / "profile.yaml").read_text()
    Editor(home).save()  # no data change: files untouched
    assert (home / "profile.yaml").read_text() == before


def test_invalid_edit_is_refused_and_file_unchanged(client, home):
    before = (home / "sources.yaml").read_text()
    r = client.patch("/api/sources/alpha", json={"item_kind": "gossip"}, headers=W)
    assert r.status_code == 400
    assert (home / "sources.yaml").read_text() == before
    assert client.patch("/api/sources/nope", json={"enabled": True}, headers=W).status_code == 404


def test_sectors_editions_archive_llm(client, home):
    r = client.put("/api/sectors", headers=W, json={"sectors": [
        {"name": "Health", "keywords": ["FDA"], "tags": []},
        {"name": "Technology", "keywords": ["AI", "Linux", "AI"], "tags": ["tech"]}]})
    assert r.status_code == 200
    p = cfg.load(home).profile
    assert [s.name for s in p.sectors] == ["Health", "Technology"]
    assert p.sectors[1].keywords == ["AI", "Linux"]

    client.put("/api/editions/morning", headers=W, json={"window_hours": 12, "top": 5})
    client.put("/api/editions/evening", headers=W, json={"title": "Evening", "window_hours": 8})
    eds = cfg.load(home).profile.editions
    assert eds["morning"].window_hours == 12 and eds["morning"].top == 5 and eds["morning"].title == "Test Gazette"
    assert eds["evening"].title == "Evening"
    assert client.delete("/api/editions/evening", headers=W).status_code == 200
    assert client.delete("/api/editions/morning", headers=W).status_code == 400  # keep one

    client.put("/api/archive", headers=W, json={"path": "~/KB/News"})
    archive = cfg.load(home).profile.archive
    assert archive is not None and archive.path == "~/KB/News"

    client.put("/api/llm", headers=W, json={"llm": {"backend": "hermes", "provider": "anthropic",
                                                     "model": "claude-haiku-5-5"}})
    llm = cfg.load(home).profile.llm
    assert llm is not None
    assert (llm.backend, llm.provider, llm.model) == ("hermes", "anthropic", "claude-haiku-5-5")
    assert client.put("/api/llm", headers=W, json={"llm": {"backend": "hermes", "model": "x"}}).status_code == 400
    test = client.post("/api/llm/test", headers=W).json()
    assert test["ok"] and test["message"] == "Hello, editor."


def test_page_and_reading_editions(client, home, tmp_path):
    assert "The Gazette" in client.get("/").text
    out = tmp_path / "out"
    out.mkdir()
    (out / "2026-12-07-0700-morning-big-news.html").write_text("<title>Test — Big &amp; news</title><h1>edition</h1>")
    s = client.get("/api/state").json()
    assert s["recent"][0]["file"] == "2026-12-07-0700-morning-big-news.html"
    assert s["recent"][0]["edition"] == "morning" and s["recent"][0]["title"] == "Big & news"
    assert client.get("/read/2026-12-07-0700-morning-big-news.html").text.endswith("<h1>edition</h1>")
    assert client.get("/read/..%2Fsources.yaml").status_code == 404


def test_beat_description_and_private_classify_opt_in(client, home):
    client.put("/api/sectors", headers=W, json={"sectors": [
        {"name": "Technology", "keywords": ["AI"], "tags": ["tech"], "description": "computing and the tech industry"},
        {"name": "Health", "keywords": ["FDA"], "tags": []}]})
    state = client.get("/api/state").json()
    assert state["sectors"][0]["description"] == "computing and the tech industry"
    assert "description" not in (home / "profile.yaml").read_text().split("Health", 1)[1].split("\n", 1)[0]

    client.post("/api/sources", headers=W, json={"id": "letter", "url": "https://x.test/feed?t={secret}",
                                                 "secret": "env:LETTER_TOKEN"})
    client.patch("/api/sources/letter", headers=W, json={"classify": True})
    assert cfg.load(home).source("letter").classify is True
    client.patch("/api/sources/letter", headers=W, json={"classify": None})
    assert cfg.load(home).source("letter").classify is None


def test_lean_is_validated_and_round_trips(client, home):
    assert client.patch("/api/sources/alpha", headers=W, json={"lean": "far-left"}).status_code == 400
    assert client.patch("/api/sources/alpha", headers=W, json={"lean": "lean-right"}).status_code == 200
    assert cfg.load(home).source("alpha").lean == "lean-right"
    assert "lean: lean-right" in (home / "sources.yaml").read_text()
    client.patch("/api/sources/alpha", headers=W, json={"lean": None})
    assert cfg.load(home).source("alpha").lean == ""
    assert "lean" not in (home / "sources.yaml").read_text()
    assert client.get("/api/state").json()["leans"][0] == "left"


def test_edition_style_round_trips(client, home):
    assert client.get("/api/state").json()["editions"][0]["style"] == "synopsis"
    assert client.put("/api/editions/morning", headers=W, json={"style": "tabloid"}).status_code == 400
    assert client.put("/api/editions/morning", headers=W, json={"style": "full"}).status_code == 200
    assert cfg.load(home).profile.editions["morning"].style == "full"
    # other edition fields survive a style change
    assert cfg.load(home).profile.editions["morning"].window_hours == 24


def test_new_edition_key_lands_above_following_comments(home):
    path = home / "profile.yaml"
    text = path.read_text().replace(
        "  morning: {title: Test Gazette, window_hours: 24, top: 3, per_sector: 2}\n",
        "  morning:\n    title: Test Gazette\n    window_hours: 24\n    top: 3\n    per_sector: 2\n",
    ).replace("sinks:", "\n# Where output goes.\nsinks:")
    assert "per_sector: 2\n\n# Where" in text
    path.write_text(text)
    ed = Editor(home)
    ed.set_edition("morning", {"style": "full"})
    ed.save()
    out = path.read_text()
    assert "per_sector: 2\n    style: full\n" in out
    assert out.index("style: full") < out.index("# Where output goes.")
    assert cfg.load(home).profile.editions["morning"].style == "full"
