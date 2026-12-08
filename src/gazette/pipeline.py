"""The brief pipeline: fetch → store → collate → write → render → deliver."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from . import judge, paths, sources
from .collate import collate
from .config import FEED_KINDS, NEWS_KINDS, Config
from .llm import ChatModel, from_config
from .models import Edition
from .render import deliver
from .store import Store
from .write import TOP_SECTION, write_edition


@dataclass
class FetchReport:
    fetched: int
    new: int
    errors: dict[str, str] = field(default_factory=dict)


def fetch(config: Config, client: httpx.Client | None = None, now: datetime | None = None) -> FetchReport:
    client = client or sources.make_client(state_dir=paths.state_dir(config.home))
    now = now or datetime.now(UTC)
    items, errors = sources.fetch_all(config.sources, client)
    store = Store(paths.state_dir(config.home) / "gazette.db")
    try:
        known = store.known([i.id for i in items])
        new = store.add(items, now=now)
        per_source: dict[str, list[int]] = {}
        for i in items:
            counts = per_source.setdefault(i.source_id, [0, 0])
            counts[0] += 1
            counts[1] += i.id not in known
        rows = [(s.id, s.id not in errors, *per_source.get(s.id, [0, 0]), errors.get(s.id, ""))
                for s in config.sources if s.enabled and s.kind in FEED_KINDS]
        store.log_fetches(rows, now)
    finally:
        store.close()
    return FetchReport(fetched=len(items), new=new, errors=errors)


def brief(
    config: Config,
    edition_name: str | None = None,
    *,
    use_llm: bool = True,
    model: ChatModel | None = None,
    client: httpx.Client | None = None,
    now: datetime | None = None,
    skip_fetch: bool = False,
    judge_transport: httpx.BaseTransport | None = None,
    style: str | None = None,
) -> tuple[Edition, list[Path], FetchReport | None]:
    now = now or datetime.now(UTC)
    editions = config.profile.editions
    name = edition_name or next(iter(editions))
    if name not in editions:
        raise KeyError(f"no edition named {name!r}; have {sorted(editions)}")
    spec = editions[name]

    report = None if skip_fetch else fetch(config, client, now=now)
    notes: list[str] = []
    store = Store(paths.state_dir(config.home) / "gazette.db")
    try:
        items = store.recent(spec.window_hours, now=now)
        # Only consider items from currently configured sources.
        configured = {s.id for s in config.sources if s.enabled}
        items = [i for i in items if i.source_id in configured]
        # Briefs are news. Research, data and reference items wait for ask-mode reports.
        items = [i for i in items if i.kind in NEWS_KINDS]

        jev = judge.from_config(config, notes, transport=judge_transport)
        usage = judge.Usage()
        if jev:
            try:
                judge.judge([i for i in items if judge.may_send(i, config)], jev, store,
                            judge.item_questions(config.profile.sectors), usage=usage)
            except judge.JudgeError as exc:
                notes.append(f"classifier failed ({exc}); sectors matched by keywords")
                jev = None

        top, sectors = collate(items, config, spec)
        if jev:
            try:
                judge.annotate(config, store, jev, top + [s for ss in sectors.values() for s in ss],
                               client or sources.make_client(state_dir=paths.state_dir(config.home)), usage)
            except judge.JudgeError as exc:
                notes.append(f"classifier failed during the frame pass ({exc})")
            notes.append(judge.usage_note(usage))
    finally:
        store.close()

    if use_llm and model is None:
        model = from_config(config.profile.llm, notes)
    plan = [(TOP_SECTION, top)] + list(sectors.items())
    edition = write_edition(spec.title, name, plan, model=model if use_llm else None, now=now,
                            style=style or spec.style)
    edition.notes = notes + edition.notes
    if report:
        edition.source_errors = report.errors
    written = deliver(edition, config.profile.sinks, config.home / "editions")
    return edition, written, report
