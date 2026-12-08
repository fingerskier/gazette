from __future__ import annotations

import re

import httpx

from gazette import config as cfg
from gazette import pipeline
from gazette.render import render
from gazette.sources import make_client

from .conftest import NOW, FakeModel


def run(home, transport, **kw):
    config = cfg.load(home)
    kw.setdefault("style", "full")  # these tests check the newspaper; synopsis has its own tests
    return pipeline.brief(config, client=make_client(transport), now=NOW, **kw)


def test_extractive_brief_end_to_end(home, transport, tmp_path):
    edition, written, report = run(home, transport, use_llm=False)

    assert report is not None
    assert report.errors.keys() == {"broken"}  # one bad source does not sink the edition
    assert edition.writer == "extractive"

    # The chip bill is carried by two publishers -> clustered, ranked first, promoted to the front.
    lead = edition.lead
    assert lead is not None and "emiconductor" in edition.headline
    assert lead.grade == "corroborated"
    assert len(lead.body) == 1  # the second publisher's report, beneath the lede
    assert edition.sections[0].title == "Top Stories"
    assert all("emiconductor" not in ws.headline for ws in edition.sections[0].stories)

    titles = [s.title for s in edition.sections]
    assert titles == ["Top Stories", "Technology", "Health"]
    health = edition.sections[2].stories[0]
    assert health.grade == "primary record"

    # Out-of-window items are excluded.
    html = (tmp_path / "out" / written[0].name).read_text()
    assert "Old story outside window" not in html

    # Every cited number has a footnote and every footnote is cited.
    cited = {n for s in edition.sections for ws in s.stories for seg in ws.body for n in seg.cites}
    cited |= set(edition.lede.cites) | {n for seg in lead.body for n in seg.cites}
    assert cited == {c.number for c in edition.citations}
    assert sorted(cited) == list(range(1, len(cited) + 1))

    assert {p.suffix for p in written} == {".html", ".md"}
    md = next(p for p in written if p.suffix == ".md").read_text()
    assert md.startswith("---\ntitle:")
    for n in cited:
        assert f"[^{n}]:" in md


def test_dedupe_by_normalized_url(home, transport):
    run(home, transport, use_llm=False)
    _, _, report = run(home, transport, use_llm=False)
    assert report is not None and report.new == 0


def test_llm_citations_validated_and_qualified(home, transport):
    reply = {
        "headline": "Senate tightens chip exports",
        "lede": {"text": "The Senate passed export controls.", "cites": [1, 2]},
        "stories": [
            {"id": "S1", "headline": "Chip controls pass", "body": [
                {"text": "The vote was 71-29.", "cites": [1]},
                {"text": "A fabricated claim.", "cites": [999]},
                {"text": "Analysts expect retaliation.", "cites": [], "qualifier": "unverified"},
                {"text": "Bare claim with nothing.", "cites": []},
                {"text": "Weird qualifier.", "cites": [2], "qualifier": "trust me"},
            ]},
        ],
    }
    model = FakeModel(reply)
    edition, written, _ = run(home, transport, model=model)

    assert edition.writer == "fake-model"
    assert edition.headline == "Senate tightens chip exports"
    body = edition.sections[0].stories[0].body
    by_text = {s.text: s for s in body}
    assert by_text["A fabricated claim."].qualifier == "citation removed"
    assert by_text["A fabricated claim."].cites == []
    assert by_text["Analysts expect retaliation."].qualifier == "unverified"
    assert by_text["Bare claim with nothing."].qualifier == "uncited"
    assert by_text["Weird qualifier."].qualifier == "unverified"
    # Stories the model skipped fall back to extractive copy.
    assert any("extractive" in n for n in edition.notes)
    assert "[1]" in model.prompts[0]

    html = render(edition, "html")
    assert "citation removed" in html
    for n in re.findall(r'href="#c(\d+)"', html):
        assert f'id="c{n}"' in html


def test_llm_garbage_falls_back(home, transport):
    edition, _, _ = run(home, transport, model=FakeModel("I cannot help with that."))
    assert edition.writer == "extractive"
    assert any("LLM writer failed" in n for n in edition.notes)


def test_private_source_secret_from_env(tmp_path, monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("x-key")
        return httpx.Response(200, text='<rss version="2.0"><channel><title>P</title>'
                              '<item><title>Members only</title><link>https://p.test/1</link></item></channel></rss>')

    src = cfg.parse_source({"id": "p", "kind": "rss", "url": "https://p.test/rss?t={secret}",
                            "secret": "env:P_TOKEN", "headers": {"x-key": "{secret}"}})
    assert src.private  # a credential implies private
    monkeypatch.setenv("P_TOKEN", "s3cr3t")
    from gazette.sources import fetch_rss
    items = fetch_rss(src, make_client(httpx.MockTransport(handler)))
    assert seen == {"url": "https://p.test/rss?t=s3cr3t", "auth": "s3cr3t"}
    assert items[0].private
