from __future__ import annotations

import pytest

from gazette import cli, paths
from gazette import config as cfg
from gazette.collate import cluster
from gazette.config import LLMConfig
from gazette.models import Item, normalize_url


def test_user_dir_inside_repo_is_refused():
    root = paths.engine_root()
    assert root is not None
    with pytest.raises(paths.UserDirError):
        paths.user_dir(root / "user")


def test_user_dir_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GAZETTE_HOME", str(tmp_path / "g"))
    assert paths.user_dir() == (tmp_path / "g").resolve()


def test_init_writes_examples_that_load(tmp_path):
    home = tmp_path / "g"
    assert cli.main(["--home", str(home), "init"]) == 0
    config = cfg.load(home)
    assert any(s.general for s in config.sources)
    assert config.profile.sectors
    assert (home / ".gitignore").read_text().startswith("state/")


def test_source_round_trip(tmp_path):
    src = cfg.parse_source({"id": "x", "kind": "rss", "url": "https://x.test/rss", "tags": ["general"]})
    tmp_path.joinpath("sources.yaml").write_text("sources: []\n")
    cfg.save_sources(tmp_path, [src])
    assert cfg.load_sources(tmp_path)[0] == src


def test_bad_config_rejected():
    with pytest.raises(cfg.ConfigError):
        cfg.parse_source({"id": "x", "kind": "telepathy"})
    with pytest.raises(cfg.ConfigError):
        cfg.parse_source({"id": "x", "kind": "rss"})


def test_normalize_url_strips_tracking():
    assert normalize_url("http://www.Example.com/a/?utm_source=x&id=3#frag") == "https://example.com/a?id=3"


def _item(title, summary="", pub="p"):
    return Item(source_id=pub, url=f"https://{pub}.test/{abs(hash(title))}", title=title,
                summary=summary, publisher=pub, published=None)


def test_cluster_merges_same_event_not_generic_overlap():
    items = [
        _item("Senate passes semiconductor export control bill", pub="a"),
        _item("Semiconductor export control bill clears Senate", pub="b"),
        _item("Senate confirms new ambassador", pub="c"),
        _item("Trump says tariffs coming", pub="d"),
        _item("Trump says he will visit Ohio", pub="e"),
    ]
    stories = cluster(items)
    sizes = sorted(len(s.items) for s in stories)
    assert sizes == [1, 1, 1, 2]


def test_feed_boilerplate_does_not_merge_unrelated_items():
    hn = "Article URL: https://x Comments URL: https://news.ycombinator.com Points: 10 Comments: 3"
    items = [_item(t, hn, pub="hn") for t in (
        "Linux kernel flaw enables firewall bypass", "Open-weight speech recognition model",
        "GitHub needs moderation primitives", "LoRa for an off-grid alpine hut", "P-256 dies at 29",
    )]
    assert len(cluster(items)) == 5


def test_date_only_items_count_for_their_day(tmp_path):
    from datetime import UTC, datetime

    from gazette.store import Store
    store = Store(tmp_path / "t.db")
    midnight = Item(source_id="fr", url="https://fr.test/1", title="Rule", summary="", publisher="FR",
                    published=datetime(2026, 12, 7, tzinfo=UTC), kind="primary")
    old = Item(source_id="fr", url="https://fr.test/0", title="Old rule", summary="", publisher="FR",
               published=datetime(2026, 12, 5, tzinfo=UTC), kind="primary")
    store.add([midnight, old])
    got = store.recent(6, now=datetime(2026, 12, 7, 21, 0, tzinfo=UTC))
    assert [i.title for i in got] == ["Rule"]


def test_openai_compatible_wire_format(monkeypatch):
    import json

    import httpx

    from gazette.config import LLMConfig
    from gazette.llm import OpenAICompatible, parse_json

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": '```json\n{"headline": "x"}\n```'}}]})

    monkeypatch.setenv("K", "abc")
    model = OpenAICompatible(LLMConfig(base_url="http://llm.test/v1/", model="m", api_key="env:K"),
                             transport=httpx.MockTransport(handler))
    reply = model.complete("sys", "user")
    assert seen["path"] == "/v1/chat/completions"
    assert seen["auth"] == "Bearer abc"
    assert seen["body"]["model"] == "m"
    assert [m["role"] for m in seen["body"]["messages"]] == ["system", "user"]
    assert parse_json(reply) == {"headline": "x"}


def test_hermes_backend_round_trip():
    import json
    import subprocess

    from gazette.llm import HermesModel, LLMError

    seen = {}

    def fake_run(argv, input, **kw):
        seen["argv"], seen["req"] = argv, json.loads(input)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"content": '{"ok": 1}'}), stderr="")

    cfg = LLMConfig(backend="hermes", provider="anthropic", model="claude-haiku-5-5")
    model = HermesModel(cfg, runtime=(["/py", "-I"], "/opt/hermes"), run=fake_run)
    assert model.complete("sys", "usr") == '{"ok": 1}'
    assert seen["argv"][:3] == ["/py", "-I", "-c"] and "ROOT = '/opt/hermes'" in seen["argv"][3]
    assert seen["req"]["provider"] == "anthropic" and seen["req"]["messages"][1]["content"] == "usr"

    def failing(argv, input, **kw):
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"error": "no credentials"}), stderr="")

    with pytest.raises(LLMError, match="no credentials"):
        HermesModel(cfg, runtime=(["/py"], "/r"), run=failing).complete("s", "u")


def test_llm_config_validation():
    from gazette.config import ConfigError

    with pytest.raises(ConfigError):
        LLMConfig(model="m")  # openai backend needs base_url
    with pytest.raises(ConfigError):
        LLMConfig(model="m", backend="hermes")  # hermes backend needs provider


def test_sector_tag_needs_majority_of_coverage(home):
    from gazette.collate import tag_sectors
    from gazette.models import Story

    def item(source, title):
        return Item(source_id=source, url=f"https://{source}.test/{title}", title=title,
                    summary="", publisher=source, published=None)

    config = cfg.load(home)
    wire = Story(items=[item("alpha", "Ship sinks"), item("beta", "Ship sinks"), item("tech", "Ship sinks")])
    trade = Story(items=[item("tech", "Chip fab opens"), item("alpha", "Chip fab opens")])
    keyword = Story(items=[item("alpha", "New AI law"), item("beta", "New AI law")])
    tag_sectors([wire, trade, keyword], config)
    assert wire.sectors == []  # one tech outlet carrying wire copy
    assert trade.sectors == []  # tie is not a majority
    assert keyword.sectors == ["Technology"]


def test_story_coverage_counts_publishers_by_outlet_lean():
    from gazette.collate import coverage
    from gazette.config import Config, Source, parse_profile
    from gazette.models import Item, Story, WrittenStory

    config = Config(home=None, profile=parse_profile({}), sources=[  # type: ignore[arg-type]
        Source(id="l", kind="rss", url="x", lean="left"), Source(id="l2", kind="rss", url="x", lean="lean-left"),
        Source(id="l3", kind="rss", url="x", lean="left"), Source(id="w", kind="rss", url="x")])
    item = lambda sid, pub, n: Item(sid, f"https://{sid}.test/{n}", "t", "s", pub, None)
    story = Story([item("l", "Left Daily", 1), item("l", "Left Daily", 2), item("l2", "Leanish", 3),
                   item("l3", "Left Weekly", 4), item("w", "Wire", 5)])
    coverage([story], config)
    assert story.coverage == {"left": 2, "lean-left": 1}
    assert WrittenStory("h", [], "g", coverage=story.coverage).one_sided == "left"
    assert WrittenStory("h", [], "g", coverage={"left": 2, "center": 1}).one_sided is None
    assert WrittenStory("h", [], "g", coverage={"right": 2}).one_sided is None  # too few to say
