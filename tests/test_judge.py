from __future__ import annotations

import json

import httpx
import pytest

from gazette import config as cfg
from gazette import judge, pipeline
from gazette.config import Classify, Source
from gazette.models import Item, Story
from gazette.store import Store

from .conftest import NOW


class FakeJev:
    """Answers System One requests from keywords in the state, and records every request."""

    def __init__(self, status: int = 200):
        self.requests: list[dict] = []
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/systemone"
        assert request.headers["authorization"] == "Bearer test-key"
        body = json.loads(request.content)
        self.requests.append(body)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "nope"})
        art = json.dumps(body["state"]).lower()
        answers = {}
        for key, q in body["questions"].items():
            if q["type"] == "choice":
                opts = list(q["criteria"])
                pick = ("technology" if "chip" in art or " ai " in art else "politics" if "senate" in art
                        else "health" if "fda" in art else "society") if key == "topic" else "report"
                answers[key] = {"type": "choice", "choice": pick, "confidence": 0.9,
                                "probabilities": {o: (0.95 if o == pick else 0.05 / (len(opts) - 1)) for o in opts}}
            elif q["type"] == "score":
                answers[key] = {"type": "score", "score": 1.0, "confidence": 0.8,
                                "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0, "4": 0}}
            else:
                yes = {
                    "partisan": "senate" in art,
                    "beat:Technology": "chip" in art or "semiconductor" in art,  # not the AI benchmark story
                    "beat:Health": "fda" in art,
                    "frame:institutionalist": "export control" in art,
                }.get(key, False)
                answers[key] = {"type": "noul", "noul": 0.92 if yes else 0.04}
        return httpx.Response(200, json={"model": body["model"], "answers": answers,
                                         "usage": {"input_tokens": 500, "output_tokens": 10}})


@pytest.fixture
def classified(home, monkeypatch):
    monkeypatch.setenv("TEST_TYPESAFE", "test-key")
    profile = home / "profile.yaml"
    profile.write_text(profile.read_text() + "classify: {api_key: \"env:TEST_TYPESAFE\"}\n")
    return home


def test_brief_judges_once_and_places_stories_by_beat(classified, transport):
    jev = FakeJev()
    config = cfg.load(classified)
    edition, written, _ = pipeline.brief(config, "morning", use_llm=False, client=httpx.Client(transport=transport),
                                         now=NOW, judge_transport=httpx.MockTransport(jev), style="full")
    first = len(jev.requests)
    assert first == 5  # every public item in the window, one request each
    assert set(jev.requests[0]["questions"]) == {"topic", "tone", "form", "partisan", "beat:Technology",
                                                 "beat:Health"}
    assert jev.requests[0]["model"] == "jev-1.14.0"

    # The AI story matches the Technology keywords and source tag, but the classifier says the
    # beat is about chips, so it is left off; the chips story (on the front page) is Technology.
    sections = {s.title: [st.headline for st in s.stories] for s in edition.sections}
    assert "New AI model tops coding benchmark" not in sections.get("Technology", [])
    assert any("FDA" in n or "Health" in n for n in sections)
    html = written[0].read_text()
    assert "partisan issue" in html and "politics" in html and "Classified by Jev" in html

    pipeline.brief(cfg.load(classified), "morning", use_llm=False, client=httpx.Client(transport=transport),
                   now=NOW, skip_fetch=True, judge_transport=httpx.MockTransport(jev))
    assert len(jev.requests) == first  # nothing re-asked


def test_changed_question_is_reasked_alone(classified, transport):
    jev = FakeJev()
    pipeline.brief(cfg.load(classified), "morning", use_llm=False, client=httpx.Client(transport=transport),
                   now=NOW, judge_transport=httpx.MockTransport(jev))
    before = len(jev.requests)
    profile = classified / "profile.yaml"
    profile.write_text(profile.read_text().replace('[FDA, "medical device"]', '[FDA, "medical device", vaccine]'))
    pipeline.brief(cfg.load(classified), "morning", use_llm=False, client=httpx.Client(transport=transport),
                   now=NOW, skip_fetch=True, judge_transport=httpx.MockTransport(jev))
    again = jev.requests[before:]
    assert again and all(set(r["questions"]) == {"beat:Health"} for r in again)


def test_without_a_key_keywords_decide_and_the_edition_says_so(home, transport, monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    profile = home / "profile.yaml"
    profile.write_text(profile.read_text() + "classify: true\n")
    edition, _, _ = pipeline.brief(cfg.load(home), "morning", use_llm=False,
                                   client=httpx.Client(transport=transport), now=NOW)
    assert any("classifier unavailable" in n for n in edition.notes)
    assert any(st.headline == "New AI model tops coding benchmark"
               for s in edition.sections if s.title == "Technology" for st in s.stories) or \
        edition.lead and edition.lead.headline == "New AI model tops coding benchmark"


def test_rejected_key_falls_back(classified, transport):
    edition, _, _ = pipeline.brief(cfg.load(classified), "morning", use_llm=False,
                                   client=httpx.Client(transport=transport), now=NOW,
                                   judge_transport=httpx.MockTransport(FakeJev(status=401)))
    assert any("classifier failed" in n and "401" in n for n in edition.notes)


def test_private_items_stay_home_unless_the_source_opts_in():
    config = cfg.Config(home=None, profile=None, sources=[  # type: ignore[arg-type]
        Source(id="letter", kind="rss", private=True),
        Source(id="shared", kind="rss", private=True, classify=True),
        Source(id="optout", kind="rss", classify=False),
    ])
    item = lambda sid, private: Item(sid, f"https://{sid}.test/x", "t", "s", "P", None, private=private)
    assert not judge.may_send(item("letter", True), config)
    assert judge.may_send(item("shared", True), config)
    assert not judge.may_send(item("optout", False), config)
    assert judge.may_send(item("unknown", False), config)


def test_frames_only_for_partisan_items_with_text(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_TYPESAFE", "test-key")
    fake = FakeJev()
    jev = judge.Jev(Classify(api_key="env:TEST_TYPESAFE"), transport=httpx.MockTransport(fake))
    store = Store(tmp_path / "g.db")
    body = "The Senate passed export control rules. " * 20
    hot = Item("a", "https://a.test/1", "Senate passes export control bill", "Senate vote", "A", NOW, text=body)
    cold = Item("b", "https://b.test/1", "Bakery wins award", "Cake", "B", NOW, text="Cake " * 200)
    config = cfg.Config(home=tmp_path, sources=[], profile=cfg.parse_profile({"classify": {"api_key": "env:TEST_TYPESAFE"}}))
    usage = judge.judge([hot, cold], jev, store, judge.item_questions([]))
    stories = [Story([hot]), Story([cold])]
    judge.annotate(config, store, jev, stories, client=None, usage=usage)
    frame_requests = [r for r in fake.requests if any(k.startswith("frame:") for k in r["questions"])]
    assert len(frame_requests) == 1 and "Senate passes" in json.dumps(frame_requests[0]["state"])
    sig, cold_sig = stories[0].signals, stories[1].signals
    assert sig is not None and cold_sig is not None
    assert sig.is_partisan and sig.topic == "politics" and sig.tone_label == "bad"
    assert sig.frames == {"institutionalist": pytest.approx(0.92)}
    assert cold_sig.frames == {} and not cold_sig.is_partisan
    assert usage.tokens == 1500 and usage.cost == pytest.approx(1500 * 0.042 / 1e6)
    store.close()


def test_unsure_answers_are_not_shown():
    item = Item("a", "https://a.test/1", "t", "s", "A", NOW)
    item.judgments = {
        "topic": {"choice": "politics", "probabilities": {"politics": 0.45, "world": 0.4, "crime": 0.15}},
        "tone": {"score": 0.3, "confidence": 0.2},
        "form": {"choice": "opinion", "probabilities": {"opinion": 0.55, "report": 0.45}},
        "partisan": {"noul": 0.5},
    }
    sig = judge.summarize(Story([item]))
    assert sig is not None
    assert sig.topic is None and sig.tone is None and sig.forms == {} and not sig.is_partisan


def test_describe_lists_only_confident_judgments():
    item = Item("a", "https://a.test/1", "t", "s", "A", NOW)
    assert judge.describe(item) is None
    item.judgments = {
        "topic": {"choice": "politics", "probabilities": {"politics": 0.9}},
        "tone": {"score": 3.2, "confidence": 0.7},
        "form": {"choice": "opinion", "probabilities": {"opinion": 0.8}},
        "partisan": {"noul": 0.95},
        "frame:humanitarian": {"noul": 0.85},
        "frame:libertarian": {"noul": 0.2},
    }
    assert judge.describe(item) == "topic politics, good news, opinion, partisan issue, humanitarian framing"
