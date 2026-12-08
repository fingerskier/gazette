"""Save topic aggregates (the raw collected material, not the written report) to an archive
folder such as a knowledge base, and keep a Markdown index there."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .config import Archive
from .judge import describe
from .models import Item, Story
from .render import slug

INDEX_HEADER = """# News

Topic aggregates collected by [gazette](https://github.com/fingerskier/gazette): the raw
source material (article text, summaries, official records, background) gathered for one
question, grouped by story, with publisher, date and URL for every item. These are source
material, not written summaries; judge each item by its sourcing.

## Contents

"""


def _when(item: Item) -> str:
    return item.published.strftime("%Y-%m-%d %H:%M UTC") if item.published else "undated"


def render_aggregate(
    question: str, queries: list[str], plan: list[tuple[str, list[Story]]], items: list[Item],
    now: datetime, providers: list[str], report: Path | None,
) -> str:
    planned = [i for _, stories in plan for s in stories for i in s.items]
    planned_ids = {i.id for i in planned}
    others = [i for i in items if i.id not in planned_ids]
    publishers = sorted({i.publisher for i in planned + others})
    front = {
        "title": question,
        "type": "gazette-aggregate",
        "created": now.isoformat(),
        "queries": queries,
        "providers": providers,
        "items": len(planned) + len(others),
        "publishers": len(publishers),
    }
    if report:
        front["report"] = report.as_uri()
    lines = ["---"] + [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in front.items()] + ["---", ""]
    lines += [
        f"# {question}",
        "",
        f"Raw material collected by gazette on {now.astimezone():%B %d, %Y at %I:%M %p %Z}: "
        f"{len(planned) + len(others)} items from {len(publishers)} publishers.",
        "",
        "Searches: " + "; ".join(f"“{q}”" for q in queries) + ".",
        "",
        f"Publishers: {', '.join(publishers)}.",
    ]
    for section, stories in plan:
        lines += ["", f"## {section}"]
        for story in stories:
            lead = story.items[0]
            lines += ["", f"### {lead.title}", "", f"*{story.grade}; {len(story.items)} item(s)*"]
            for item in story.items:
                lines += _item_lines(item, "####")
    if others:
        lines += ["", "## Other results", "", "*Relevant to the searches but not in the report.*"]
        for item in others:
            lines += _item_lines(item, "###")
    return "\n".join(lines).rstrip() + "\n"


def _item_lines(item: Item, heading: str) -> list[str]:
    judged = describe(item)
    return [
        "",
        f"{heading} {item.title}",
        "",
        f"- Publisher: {item.publisher}",
        f"- Published: {_when(item)}",
        f"- Kind: {item.kind}" + (" (private source)" if item.private else ""),
        *([f"- Judged (TypeSafe Jev): {judged}"] if judged else []),
        f"- URL: <{item.url}>",
        "",
        (item.text or item.summary or "(no text available)").strip(),
    ]


def save_aggregate(
    archive: Archive, question: str, queries: list[str], plan: list[tuple[str, list[Story]]],
    items: list[Item], now: datetime, providers: list[str], report: Path | None = None,
    headline: str | None = None,
) -> Path:
    folder = Path(archive.path).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{now.astimezone():%Y-%m-%d-%H%M}-{slug(question, 60)}.md"
    path = folder / name
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(render_aggregate(question, queries, plan, items, now, providers, report), encoding="utf-8")
    tmp.replace(path)

    if archive.index:
        index = folder / archive.index
        text = index.read_text(encoding="utf-8") if index.exists() else INDEX_HEADER
        count = len(items)
        entry = f"- [{question}](./{name}) — {now.astimezone():%Y-%m-%d}, {count} items"
        if headline:
            entry += f". {headline}"
        if f"(./{name})" not in text:
            sep = "\n\n" if text.rstrip().endswith("## Contents") else "\n"
            text = text.rstrip("\n") + sep + entry + "\n"
            index.write_text(text, encoding="utf-8")
    return path
