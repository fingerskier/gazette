"""Item judgments from a TypeSafe System One model (Jev).

Jev answers typed questions about an item (a choice, a 0-1 probability, or a position on
ordered levels) with calibrated probabilities. Code decides what to do with them; anything
the model is unsure about is simply not shown.

Two passes:

* item pass, over headline + summary, for every public item in an edition's window:
  topic, good or bad news, kind of writing, whether it is a partisan issue, and one
  yes/no per beat (which decides sector placement).
* frame pass, over article text, only for partisan items that made the edition: does the
  coverage frame the issue in humanitarian, libertarian or institutionalist terms?
  These are separate yes/no questions because an article can use several frames or
  none, and a forced "which one" pick always answers even when none applies.

Every answer is stored per item and per question hash, so an item is judged once and
re-judged only when a question's wording changes.
"""

from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import httpx

from . import credentials
from .config import Classify, Config, Sector
from .models import Item, Story

API = "https://api.typesafe.ai"
PRICE_PER_MTOK = 0.042  # USD, input tokens only (output is free)

YES, NO = 0.7, 0.3  # Noul bands: above YES reads as yes, below NO as no, between is unsure
SURE = 0.6  # minimum top probability before a Choice is shown

TOPICS = {
    "politics": "Elections, legislation, government actions, officials, public policy",
    "world": "War, armed conflict, terrorism, diplomacy, international security",
    "business": "Companies, markets, jobs, prices, trade, the economy",
    "technology": "Technology, computing, AI, the tech industry, science research, space",
    "health": "Medicine, disease, public health, health care, drugs and food safety",
    "religion": "Churches, faith, religious leaders and communities, religious liberty",
    "crime": "Crimes, police, courts and trials, prisons",
    "disaster": "Weather, natural disasters, climate, environment, accidents",
    "society": "Education, culture, arts, media, human interest, community life",
    "sports": "Sports and athletes",
}

FORMS = {
    "report": "Straight reporting of events and facts",
    "analysis": "Explanation or interpretation of events by a journalist",
    "opinion": "Commentary, editorial, column, or argument for a position",
    "official": "A government notice, rule, or an organisation's own press release",
    "feature": "Human-interest story, profile, review or lifestyle piece",
}

TONE_LEVELS = [
    "Very bad news: deaths, disaster, serious harm or loss",
    "Somewhat bad news: setbacks, problems, conflict, risks",
    "Neutral or mixed: routine, procedural, or balanced good and bad",
    "Somewhat good news: progress, relief, improvement",
    "Very good news: major achievement, rescue, breakthrough",
]
TONE_LABELS = ["very bad", "bad", "neutral", "good", "very good"]

FRAMES = {
    "humanitarian": "Appeals to care for people's welfare: suffering, harm, compassion, protecting the vulnerable, "
                    "fairness to the disadvantaged",
    "libertarian": "Appeals to individual liberty: personal freedom and rights, choice, free markets, limits on "
                   "government power and coercion",
    "institutionalist": "Appeals to order and legitimacy: rule of law, security, stability, proper procedure, the "
                        "authority and integrity of institutions",
}


def item_questions(sectors: list[Sector]) -> dict[str, dict[str, Any]]:
    qs: dict[str, dict[str, Any]] = {
        "topic": {"type": "choice", "instructions": "What is the main subject of the `article`?", "criteria": TOPICS},
        "tone": {"type": "score",
                 "instructions": "For the people and places most affected, is the development reported in `article` "
                                 "good news or bad news?",
                 "criteria": TONE_LEVELS},
        "form": {"type": "choice", "instructions": "What kind of writing is `article`?", "criteria": FORMS},
        "partisan": {"type": "noul",
                     "instructions": "Does `article` concern an issue that divides the political left and right?",
                     "criteria": {"true": "Elections, parties, ideological policy fights, culture-war issues, "
                                          "partisan figures",
                                  "false": "Disasters, crimes, sports, science, business news, or other topics "
                                           "without a partisan divide"}},
    }
    for sector in sectors:
        qs["beat:" + sector.name] = beat_question(sector)
    return qs


def beat_question(sector: Sector) -> dict[str, Any]:
    about = sector.description or sector.name
    q: dict[str, Any] = {"type": "noul", "instructions": f"Is `article` about {about}?"}
    if sector.keywords:
        q["criteria"] = {"true": f"{about}; for example: {', '.join(sector.keywords[:20])}",
                         "false": f"Only mentions {sector.name} in passing, or is not about it at all"}
    return q


def frame_questions() -> dict[str, dict[str, Any]]:
    return {
        "frame:" + name: {
            "type": "noul",
            "instructions": f"Does `article` frame the issue substantially in {name} terms?",
            "criteria": {"true": what, "false": "This kind of value appears only in passing or not at all"},
        }
        for name, what in FRAMES.items()
    }


def qhash(question: dict[str, Any], model: str) -> str:
    blob = json.dumps({"model": model, "q": question}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


class JudgeError(RuntimeError):
    pass


@dataclass
class Usage:
    requests: int = 0
    tokens: int = 0
    failed: int = 0
    reused: int = 0

    @property
    def cost(self) -> float:
        return self.tokens * PRICE_PER_MTOK / 1e6


class Jev:
    """Minimal System One client: one request per item, all questions answered in parallel."""

    def __init__(self, cfg: Classify, transport: httpx.BaseTransport | None = None):
        self.cfg = cfg
        key = credentials.resolve(cfg.api_key)
        self.client = httpx.Client(base_url=API, timeout=cfg.timeout, transport=transport,
                                   headers={"Authorization": f"Bearer {key}"})

    def ask(self, state: Any, questions: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], int]:
        body = {"model": self.cfg.model, "state": state, "questions": questions}
        for attempt in range(4):
            try:
                resp = self.client.post("/v1/systemone", json=body)
            except httpx.HTTPError as exc:
                if attempt == 3:
                    raise JudgeError(f"{type(exc).__name__}: {exc}") from exc
                time.sleep(1.5 * 2 ** attempt)
                continue
            if resp.status_code in (429, 529) and attempt < 3:
                time.sleep(float(resp.headers.get("retry-after") or 1.5 * 2 ** attempt))
                continue
            if resp.status_code == 401:
                raise JudgeError("TypeSafe rejected the API key (401)")
            if resp.status_code >= 400:
                raise JudgeError(f"{resp.status_code} from TypeSafe: {resp.text[:200]}")
            data = resp.json()
            return data.get("answers") or {}, int((data.get("usage") or {}).get("input_tokens") or 0)
        raise JudgeError("TypeSafe kept rate limiting")


def from_config(config: Config, notes: list[str], transport: httpx.BaseTransport | None = None) -> Jev | None:
    cfg = config.profile.classify
    if cfg is None or not cfg.enabled:
        return None
    try:
        return Jev(cfg, transport=transport)
    except credentials.SecretError as exc:
        notes.append(f"classifier unavailable ({exc}); sectors matched by keywords")
        return None


def may_send(item: Item, config: Config) -> bool:
    source = next((s for s in config.sources if s.id == item.source_id), None)
    if source is not None and source.classify is not None:
        return source.classify
    return not item.private


def item_state(item: Item) -> dict[str, Any]:
    article: dict[str, Any] = {"publisher": item.publisher, "headline": item.title}
    if item.summary:
        article["summary"] = item.summary[:700]
    elif item.text:
        article["opening"] = " ".join(item.text.split()[:150])
    return {"article": article}


def frame_state(item: Item) -> dict[str, Any]:
    return {"article": {"publisher": item.publisher, "headline": item.title, "text": item.text[:4000]}}


def judge(
    items: list[Item],
    jev: Jev,
    store,
    questions: dict[str, dict[str, Any]],
    state=item_state,
    usage: Usage | None = None,
) -> Usage:
    """Attach answers to `item.judgments`, asking Jev only for questions not already stored."""
    usage = usage or Usage()
    hashes = {k: qhash(q, jev.cfg.model) for k, q in questions.items()}
    stored = store.judgments([i.id for i in items])
    todo: list[tuple[Item, dict[str, dict[str, Any]]]] = []
    for item in items:
        have = stored.get(item.id, {})
        for key, h in hashes.items():
            if key in have and have[key][0] == h:
                item.judgments[key] = have[key][1]
        missing = {k: q for k, q in questions.items() if k not in item.judgments}
        if missing:
            todo.append((item, missing))
        else:
            usage.reused += 1

    def run(job):
        item, qs = job
        try:
            return item, jev.ask(state(item), qs), None
        except JudgeError as exc:
            return item, None, exc

    rows = []
    with ThreadPoolExecutor(max_workers=max(1, jev.cfg.workers)) as pool:
        for item, result, err in pool.map(run, todo):
            if err is not None or result is None:
                usage.failed += 1
                if err is not None and "401" in str(err):
                    raise err
                continue
            answers, tokens = result
            usage.requests += 1
            usage.tokens += tokens
            for key, ans in answers.items():
                if key in hashes:
                    item.judgments[key] = ans
                    rows.append((item.id, key, hashes[key], ans))
    store.save_judgments(rows)
    return usage


# --- reading answers --------------------------------------------------------------------

def noul(item: Item, key: str) -> float | None:
    ans = item.judgments.get(key)
    return float(ans["noul"]) if ans and "noul" in ans else None


def choice(item: Item, key: str) -> tuple[str, float] | None:
    ans = item.judgments.get(key)
    if not ans or "choice" not in ans:
        return None
    c = ans["choice"]
    return c, float((ans.get("probabilities") or {}).get(c, 0.0))


def beat_score(story: Story, sector: Sector) -> float | None:
    """Mean probability that the story's items are about this beat, or None if none were judged."""
    values = [v for v in (noul(i, "beat:" + sector.name) for i in story.items) if v is not None]
    return sum(values) / len(values) if values else None


@dataclass
class Signals:
    """What the judgments say about a story, after thresholds. Unsure answers are None."""

    topic: str | None = None
    tone: float | None = None  # 0 very bad .. 4 very good
    forms: dict[str, int] = field(default_factory=dict)  # opinion/analysis/official/feature counts
    partisan: float | None = None  # mean probability over judged items
    frames: dict[str, float] = field(default_factory=dict)  # frame -> mean probability, shown ones only
    judged: int = 0

    @property
    def tone_label(self) -> str | None:
        return None if self.tone is None else TONE_LABELS[min(4, max(0, round(self.tone)))]

    @property
    def is_partisan(self) -> bool:
        return self.partisan is not None and self.partisan >= YES

    def as_dict(self) -> dict[str, Any]:
        return {"topic": self.topic, "tone": self.tone, "tone_label": self.tone_label, "forms": self.forms,
                "partisan": self.partisan, "frames": self.frames, "judged": self.judged}


def summarize(story: Story) -> Signals | None:
    judged = [i for i in story.items if "topic" in i.judgments]
    if not judged:
        return None
    sig = Signals(judged=len(judged))

    votes: dict[str, float] = {}
    for item in judged:
        for topic, p in (item.judgments["topic"].get("probabilities") or {}).items():
            votes[topic] = votes.get(topic, 0.0) + float(p)
    topic, weight = max(votes.items(), key=lambda kv: kv[1])
    if weight / len(judged) >= SURE:
        sig.topic = topic

    tones = [i.judgments["tone"] for i in judged if "tone" in i.judgments]
    confident = [float(t["score"]) for t in tones if float(t.get("confidence") or 0) >= 0.5]
    if confident and len(confident) * 2 >= len(tones):
        sig.tone = sum(confident) / len(confident)

    for item in judged:
        c = choice(item, "form")
        if c and c[1] >= YES and c[0] != "report":
            sig.forms[c[0]] = sig.forms.get(c[0], 0) + 1

    partisan = [v for v in (noul(i, "partisan") for i in judged) if v is not None]
    if partisan:
        sig.partisan = sum(partisan) / len(partisan)

    for name in FRAMES:
        values = [v for v in (noul(i, "frame:" + name) for i in story.items) if v is not None]
        if values and sum(values) / len(values) >= YES:
            sig.frames[name] = sum(values) / len(values)
    return sig


def annotate(config: Config, store, jev: Jev, stories: list[Story], client: httpx.Client | None,
             usage: Usage, extract_limit: int = 30) -> None:
    """Frame pass for the partisan stories that made the edition, then attach Signals."""
    from . import extract

    if config.profile.classify and config.profile.classify.frames:
        partisan = [s for s in stories if (summarize(s) or Signals()).is_partisan]
        items = [i for s in partisan for i in s.items
                 if may_send(i, config) and (noul(i, "partisan") or 0) >= YES]
        if items and client is not None:
            extract.extract_texts(items, client, extract_limit)
            store.add([i for i in items if i.text])  # keep fetched text for later editions
        with_text = [i for i in items if len(i.text) >= 400]
        if with_text:
            judge(with_text, jev, store, frame_questions(), state=frame_state, usage=usage)
    for story in stories:
        story.signals = summarize(story)


def describe(item: Item) -> str | None:
    """The confident judgments on one item, in words, e.g. for raw-material archives."""
    if "topic" not in item.judgments:
        return None
    parts = []
    c = choice(item, "topic")
    if c and c[1] >= SURE:
        parts.append(f"topic {c[0]}")
    tone = item.judgments.get("tone") or {}
    if float(tone.get("confidence") or 0) >= 0.5:
        parts.append(f"{TONE_LABELS[min(4, max(0, round(float(tone['score']))))]} news")
    c = choice(item, "form")
    if c and c[1] >= YES:
        parts.append(c[0])
    p = noul(item, "partisan")
    if p is not None and p >= YES:
        parts.append("partisan issue")
        parts += [f"{name} framing" for name in FRAMES if (noul(item, "frame:" + name) or 0) >= YES]
    elif p is not None and p <= NO:
        parts.append("not partisan")
    return ", ".join(parts) or "no confident judgments"


def usage_note(usage: Usage) -> str:
    note = (f"Classified by Jev: {usage.requests} requests, {usage.tokens:,} tokens "
            f"(${usage.cost:.4f}); {usage.reused} items already judged")
    if usage.failed:
        note += f"; {usage.failed} requests failed"
    return note
