"""Supporting (non-news) sources for ask mode, and the one-page synopsis brief."""

from __future__ import annotations

import json

import httpx
import pytest

from .conftest import NOW, FakeModel, handler, rss
from gazette import config as cfg
from gazette import pipeline, search, sources
from gazette.ask import plan_sections, relevant
from gazette.collate import tokens
from gazette.models import Item, Story
from gazette.write import write_edition

THINK_FEED = rss("Think Tank", [
    ("Report: semiconductor export controls and the chip supply chain", "https://think.test/chips-report",
     "Our analysis of export controls on advanced semiconductors.", "Mon, 07 Dec 2026 13:00:00 GMT"),
])


def think_handler(request: httpx.Request) -> httpx.Response:
    if str(request.url) == "https://think.test/feed":
        return httpx.Response(200, text=THINK_FEED, headers={"content-type": "application/rss+xml"})
    return handler(request)


def add_source(home, line: str) -> None:
    path = home / "sources.yaml"
    path.write_text(path.read_text() + line + "\n")


# --- briefs ------------------------------------------------------------------------------

def test_synopsis_brief_writes_one_cited_line_per_story_with_article_links(home, transport):
    reply = {
        "headline": "Senate tightens chip exports",
        "lede": {"text": "The Senate passed chip export controls; little else moved.", "cites": [1, 2]},
        "stories": [
            {"id": "S1", "headline": "Chip export bill passes", "tldr": {"text": "Passed 71-29.", "cites": [1]}},
            {"id": "S2", "headline": "Bakery wins", "tldr": {"text": "A made-up detail.", "cites": [99]}},
        ],
    }
    model = FakeModel(reply)
    edition, written, _ = pipeline.brief(cfg.load(home), client=httpx.Client(transport=transport), now=NOW,
                                         model=model)
    assert edition.style == "synopsis" and edition.writer == "fake-model"
    stories = [st for sec in edition.sections for st in sec.stories]
    assert stories and all(len(st.body) == 1 for st in stories)
    by_head = {st.headline: st for st in stories}
    assert by_head["Chip export bill passes"].body[0].cites == [1]
    assert by_head["Bakery wins"].body[0].qualifier == "citation removed"
    assert {i.publisher for i in by_head["Chip export bill passes"].links} == {"Alpha News", "Beta Wire"}
    assert "Excerpt:" not in model.prompts[0]  # the synopsis reads summaries, not article text
    html = next(p for p in written if p.suffix == ".html").read_text()
    assert 'href="https://beta.test/senate-chips"' in html and "Chip export bill passes" in html
    md = next(p for p in written if p.suffix == ".md").read_text()
    assert "[Beta Wire](https://beta.test/senate-chips)" in md and "style: synopsis" in md


def test_synopsis_without_model_is_extractive_one_liners(home, transport):
    edition, written, _ = pipeline.brief(cfg.load(home), use_llm=False, client=httpx.Client(transport=transport),
                                         now=NOW)
    assert edition.style == "synopsis" and edition.writer == "extractive"
    assert all(len(st.body) == 1 for sec in edition.sections for st in sec.stories)
    assert edition.lead is not None and edition.lead.links  # the promoted lead still links to its articles
    md = next(p for p in written if p.suffix == ".md").read_text()
    assert "(https://alpha.test/bakery)" in md


def test_style_override_and_validation(home, transport):
    edition, _, _ = pipeline.brief(cfg.load(home), use_llm=False, client=httpx.Client(transport=transport),
                                   now=NOW, style="full")
    assert edition.style == "full"
    with pytest.raises(cfg.ConfigError):
        cfg.parse_profile({"editions": {"x": {"style": "tabloid"}}})


def test_brief_leaves_research_out_but_ask_can_find_it(home):
    add_source(home, '  - {id: think, kind: rss, url: "https://think.test/feed", tags: [general], item_kind: research, lean: right}')
    config = cfg.load(home)
    edition, _, _ = pipeline.brief(config, use_llm=False, client=httpx.Client(transport=httpx.MockTransport(think_handler)),
                                   now=NOW)
    urls = {c.item.url for c in edition.citations} | {i.url for sec in edition.sections for st in sec.stories
                                                      for i in st.links}
    assert not any("think.test" in u for u in urls)
    from gazette import paths
    found = search.store_search(paths.state_dir(home) / "gazette.db", "semiconductor export", 20)
    assert any(i.source_id == "think" and i.kind == "research" for i in found)


# --- searchable sources --------------------------------------------------------------------

WP = [
    {"id": 1, "title": "Americans&#8217; views on school choice", "url": "https://pew.test/school-choice",
     "subtype": "post", "_embedded": {"self": [{"date": "2026-10-16T15:37:16",
                                                 "excerpt": {"rendered": "<p>Most parents back school choice.</p>"}}]}},
    {"id": 2, "title": "Weekly: 10.10.26", "url": "https://pew.test/weekly", "subtype": "prc_email_campaign"},
]
SOCRATA = {"results": [{"resource": {"name": "School Accountability Ratings", "description": "TEA ratings by campus.",
                                     "columns_name": ["district", "rating"], "updatedAt": "2026-06-14T00:00:00.000Z"},
                        "permalink": "https://data.texas.test/d/nui6-x374"}]}
OPENALEX = {"results": [{"id": "https://openalex.org/W1", "title": "School choice in Texas", "doi": "https://doi.org/10.1/x",
                         "publication_date": "2023-02-01", "cited_by_count": 4,
                         "abstract_inverted_index": {"Vouchers": [0], "expand": [1], "choice.": [2]},
                         "primary_location": {"source": {"display_name": "Journal of School Choice"}}}]}


def search_handler(seen: list[str]):
    def h(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if url.startswith("https://pew.test/wp-json/wp/v2/search"):
            assert request.url.params["search"] == "school choice"
            return httpx.Response(200, json=WP)
        if url.startswith("https://api.us.socrata.com/api/catalog/v1"):
            assert request.url.params["domains"] == "data.texas.test"
            return httpx.Response(200, json=SOCRATA)
        if url.startswith("https://api.openalex.org/works"):
            assert request.url.params["filter"].startswith("from_publication_date:")
            return httpx.Response(200, json=OPENALEX)
        return httpx.Response(404)
    return h


def searchable() -> list[cfg.Source]:
    return cfg.parse_sources({"sources": [
        {"id": "pew", "kind": "wordpress", "name": "Pew Research Center", "url": "https://pew.test", "lean": "center"},
        {"id": "tx-data", "kind": "socrata", "name": "Texas Open Data", "url": "https://data.texas.test"},
        {"id": "openalex", "kind": "openalex", "name": "OpenAlex"},
    ]})


def test_search_kinds_default_item_kinds_and_need_urls():
    by_id = {s.id: s for s in searchable()}
    assert (by_id["pew"].item_kind, by_id["tx-data"].item_kind, by_id["openalex"].item_kind) == \
        ("research", "data", "research")
    with pytest.raises(cfg.ConfigError):
        cfg.parse_source({"id": "x", "kind": "wordpress"})
    news_search = cfg.parse_source({"id": "tt", "kind": "wordpress", "url": "https://t.test", "item_kind": "news"})
    assert news_search.item_kind == "news"
    assert cfg.parse_source(cfg.source_row(news_search)).item_kind == "news"  # survives a settings save
    assert "item_kind" not in cfg.source_row(by_id["pew"])


def test_searchable_sources_are_queried_not_polled():
    seen: list[str] = []
    client = sources.make_client(httpx.MockTransport(search_handler(seen)))
    items, errors = sources.fetch_all(searchable(), client)
    assert items == [] and errors == {} and seen == []

    items, errors = search.run("school choice", [], client, 10, sources=searchable())
    assert errors == {}
    by_source = {i.source_id: i for i in items}
    assert len(items) == 3  # the newsletter hit is skipped
    pew, tx, oa = by_source["pew"], by_source["tx-data"], by_source["openalex"]
    assert pew.title == "Americans’ views on school choice" and pew.kind == "research"
    assert pew.summary == "Most parents back school choice." and pew.published and pew.published.year == 2026
    assert tx.kind == "data" and "Columns: district, rating." in tx.summary
    assert oa.url == "https://doi.org/10.1/x" and oa.publisher == "Journal of School Choice"
    assert oa.summary.startswith("Vouchers expand choice.") and "(4 citations)" in oa.summary


def test_ask_plans_data_and_research_and_tells_the_writer_who_leans():
    def item(kind, title, source="s"):
        return Item(source, f"https://x.test/{abs(hash(title))}", title, title, "Pub", NOW, kind=kind)
    terms = tokens("texas school choice")
    items = [item("news", "Texas school choice vouchers launch"),
             item("data", "Texas school accountability ratings dataset"),
             item("research", "School choice in Texas: a review", source="heritage"),
             item("data", "Unrelated salon licenses"),
             item("research", "Texas school")]
    kept = [i for i in items if relevant(i, terms)]
    assert [i.title for i in kept if i.kind == "data"] == ["Texas school accountability ratings dataset"]
    plan = plan_sections(kept, terms, 10)
    assert [t for t, _ in plan] == ["Coverage", "Data", "Research"]
    model = FakeModel({"headline": "h", "lede": {"text": "t", "cites": [1]}, "stories": []})
    write_edition("T", "report", plan, model=model, now=NOW, question="texas school choice",
                  leans={"heritage": "right"})
    assert "research, issuer leans right" in model.prompts[0]
    assert "## Data" in model.prompts[0]


def test_story_grade_for_supporting_material():
    assert Story([Item("s", "https://a.test/1", "t", "s", "P", None, kind="data")]).grade == "data"
    assert Story([Item("s", "https://a.test/2", "t", "s", "P", None, kind="research")]).grade == "research"


def test_synopsis_reply_json_shape_is_documented():
    from gazette.write import SYNOPSIS
    start = SYNOPSIS.index("{\n")
    end = SYNOPSIS.index("Keep every story id")
    shape = json.loads(SYNOPSIS[start:end].replace("[1, 2]", "[1]"))
    assert set(shape) == {"headline", "lede", "stories"} and "tldr" in shape["stories"][0]


def test_site_searches_fall_back_to_each_keyword_ranked_by_matches():
    assert search.keywords("What about the Texas school vouchers?") == ["vouchers", "school", "texas"]
    asked: list[str] = []
    datasets = {
        "measles": [{"resource": {"name": "Measles cases by year", "description": "Measles outbreak counts."},
                     "permalink": "https://d.test/measles"},
                    {"resource": {"name": "Measles vaccination coverage", "description": ""},
                     "permalink": "https://d.test/mmr"}],
        "outbreak": [{"resource": {"name": f"Restaurant outbreak grading {n}", "description": ""},
                      "permalink": f"https://d.test/restaurants/{n}"} for n in range(5)],
    }

    def h(request: httpx.Request) -> httpx.Response:
        q = request.url.params["q"]
        asked.append(q)
        return httpx.Response(200, json={"results": datasets.get(q, [])})
    src = searchable()[1]
    items = search.search_socrata(src, "measles outbreak", sources.make_client(httpx.MockTransport(h)), 5)
    assert asked == ["measles outbreak", "outbreak", "measles"]
    titles = [i.title for i in items]
    assert titles[0] == "Measles cases by year" and len(titles) == 5  # both words matched, ranked first
    assert "Measles vaccination coverage" in titles  # one keyword's hits do not crowd out another's
