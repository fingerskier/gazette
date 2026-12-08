"""Ask mode: research one topic across search providers and your own store.

question → search (all providers) → model proposes follow-up queries → search again
→ dedupe and keep relevant → extract article text → group into sections
→ write a cited report → deliver to sinks → save the raw aggregate to the archive.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from . import extract, judge, paths, search, sources
from .archive import save_aggregate
from .collate import cluster, tokens
from .config import SEARCH_KINDS, Config
from .llm import ChatModel, LLMError, from_config, parse_json
from .models import Edition, Item, Story
from .render import deliver
from .store import Store
from .write import write_edition

SECTIONS = (
    ("Coverage", ("news",)),
    ("Official Records", ("primary",)),
    ("Data", ("data",)),
    ("Research", ("research",)),
    ("Background", ("reference",)),
    ("Discussion", ("community",)),
)

FOLLOWUP_SYSTEM = """You are a research editor planning searches for a news report.
Given the reader's question and the first round of search results, propose up to {n}
short search queries that would fill the biggest gaps: official or primary records,
other perspectives, essential background, or the latest developments. Do not repeat
the original question. Reply with JSON only: {{"queries": ["...", "..."]}}"""


@dataclass
class AskResult:
    edition: Edition
    written: list[Path]
    archived: Path | None
    queries: list[str]
    items: list[Item]
    errors: dict[str, str] = field(default_factory=dict)


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def dedupe(items: list[Item]) -> list[Item]:
    """One item per URL and per (publisher, title); prefer the copy with more content."""
    best: dict[tuple[str, str], Item] = {}
    seen_ids: set[str] = set()
    for item in items:
        if item.id in seen_ids:
            continue
        seen_ids.add(item.id)
        key = (item.publisher.lower(), _norm_title(item.title))
        current = best.get(key)
        if current is None or _richness(item) > _richness(current):
            best[key] = item
    return list(best.values())


def _richness(item: Item) -> tuple:
    return (bool(item.text), "news.google.com" not in item.url, len(item.summary))


def relevance(item: Item, terms: set[str]) -> int:
    return len(terms & tokens(f"{item.title} {item.summary}"))


def relevant(item: Item, terms: set[str]) -> bool:
    """News must share a term with the searches; supporting material must be about them."""
    if item.kind in ("reference", "data"):
        return bool(terms & tokens(item.title)) and relevance(item, terms) >= min(2, len(terms))
    if item.kind == "research":  # very short titles are catalogue noise ("Texas", "Introduction")
        return len(item.title.split()) >= 3 and relevance(item, terms) >= min(2, len(terms))
    return relevance(item, terms) > 0


def plan_sections(items: list[Item], terms: set[str], max_stories: int) -> list[tuple[str, list[Story]]]:
    plan = []
    for title, kinds in SECTIONS:
        group = [i for i in items if i.kind in kinds]
        if not group:
            continue
        stories = cluster(group)
        stories.sort(key=lambda s: (
            max(relevance(i, terms) for i in s.items),
            len(s.publishers),
            max((i.published.timestamp() for i in s.items if i.published), default=0.0),
        ), reverse=True)
        limit = max_stories if title == "Coverage" else max(2, max_stories // 3)
        plan.append((title, stories[:limit]))
    return plan


def propose_followups(model: ChatModel, question: str, items: list[Item], n: int) -> list[str]:
    listing = "\n".join(f"- {i.publisher}: {i.title}" for i in items[:40])
    reply = parse_json(model.complete(
        FOLLOWUP_SYSTEM.format(n=n), f"Question: {question}\n\nFirst-round results:\n{listing}"
    ))
    queries = [str(q).strip() for q in reply.get("queries") or [] if str(q).strip()]
    return [q for q in queries if q.lower() != question.lower()][:n]


def ask(
    config: Config,
    question: str,
    *,
    use_llm: bool = True,
    model: ChatModel | None = None,
    client: httpx.Client | None = None,
    now: datetime | None = None,
    save: bool = True,
    followups: bool = True,
    judge_transport: httpx.BaseTransport | None = None,
) -> AskResult:
    now = now or datetime.now(UTC)
    scfg = config.profile.search
    client = client or sources.make_client(state_dir=paths.state_dir(config.home))
    db = paths.state_dir(config.home) / "gazette.db"
    notes: list[str] = []
    if use_llm and model is None:
        model = from_config(config.profile.llm, notes)
    if not use_llm:
        model = None

    searchable = [s for s in config.sources if s.enabled and s.kind in SEARCH_KINDS]
    items, errors = search.run(question, scfg.providers, client, scfg.per_provider, db, sources=searchable)
    queries = [question]
    if model and followups and scfg.followups:
        try:
            extra = propose_followups(model, question, dedupe(items), scfg.followups)
        except LLMError as exc:
            extra = []
            notes.append(f"follow-up planning failed ({exc})")
        # Follow-ups skip slow-moving background providers already covered by the question.
        providers = [p for p in scfg.providers if p not in ("wikipedia",)]
        for q in extra:
            more, errs = search.run(q, providers, client, max(5, scfg.per_provider // 2), db,
                                    sources=searchable, source_limit=3)
            items.extend(more)
            errors.update({f"{k} ({q})": v for k, v in errs.items()})
        queries += extra

    terms = set().union(*(tokens(q) for q in queries))
    items = [i for i in dedupe(items) if relevant(i, terms)]
    items.sort(key=lambda i: (relevance(i, terms), i.published or datetime.min.replace(tzinfo=UTC)), reverse=True)
    resolved, unresolved = search.resolve_links(items, client, scfg.extract)  # paced: ~2 requests per link
    if resolved:
        items = dedupe(items)  # resolved links can reveal duplicates of other providers' results
    if unresolved:
        notes.append(f"{unresolved} Google News links could not be resolved to publisher pages "
                     "(no article text); they still open in a browser")

    failures = extract.extract_texts(items, client, scfg.extract)
    if failures:
        notes.append(f"full text unavailable for {len(failures)} articles; used their summaries")

    store = Store(db)
    try:
        store.add(items, now=now)
        plan = plan_sections(items, terms, scfg.max_stories)
        jev = judge.from_config(config, notes, transport=judge_transport)
        if jev:
            usage = judge.Usage()
            try:
                judge.judge([i for i in items if judge.may_send(i, config)], jev, store,
                            judge.item_questions([]), usage=usage)
                judge.annotate(config, store, jev, [s for _, ss in plan for s in ss], client, usage)
                notes.append(judge.usage_note(usage))
            except judge.JudgeError as exc:
                notes.append(f"classifier failed ({exc})")
    finally:
        store.close()

    title = next(iter(config.profile.editions.values())).title if config.profile.editions else "The Gazette"
    edition = write_edition(title, "report", plan, model=model, now=now, question=question,
                            leans={s.id: s.lean for s in config.sources if s.lean})
    edition.notes = notes + edition.notes
    edition.source_errors = errors
    written = deliver(edition, config.profile.sinks, config.home / "editions")

    archived = None
    if save and config.profile.archive:
        report = next((p for p in written if p.suffix == ".html"), None)
        archived = save_aggregate(config.profile.archive, question, queries, plan, items, now,
                                  providers=scfg.providers, report=report, headline=edition.headline)
    return AskResult(edition, written, archived, queries, items, errors)
