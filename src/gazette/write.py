"""Turn ranked stories into written copy with verified citations.

Rules (from the spec):
* The writer may say anything, but copy that is not backed by a fetched item is
  visibly qualified (unverified / disputed / opinion / uncited).
* Every citation must resolve to an item the engine actually fetched. Citations
  that do not are stripped and the copy is marked "citation removed".
"""

from __future__ import annotations

from datetime import UTC, datetime

from .llm import ChatModel, LLMError, parse_json
from .models import Citation, Edition, Item, Section, Segment, Story, WrittenStory

QUALIFIERS = {"unverified", "disputed", "opinion", "uncited", "citation removed"}
TOP_SECTION = "Top Stories"
EXCERPT_WORDS = 220


class Numbering:
    """Edition-wide citation numbers, assigned in order of first appearance."""

    def __init__(self) -> None:
        self.by_id: dict[str, Citation] = {}

    def cite(self, item: Item) -> int:
        if item.id not in self.by_id:
            self.by_id[item.id] = Citation(number=len(self.by_id) + 1, item=item)
        return self.by_id[item.id].number

    @property
    def valid(self) -> set[int]:
        return {c.number for c in self.by_id.values()}

    def citations(self) -> list[Citation]:
        return sorted(self.by_id.values(), key=lambda c: c.number)


def lead_item(story: Story) -> Item:
    """The item that best carries the story: primary records first, then the fullest copy."""
    return max(story.items, key=lambda i: (i.kind == "primary", len(i.summary) + min(len(i.text), 400),
                                           i.published or datetime.min.replace(tzinfo=UTC)))


def opening(item: Item, words: int = 70) -> str:
    """Best short copy for an item: its summary, else the start of its article text."""
    if len(item.summary) >= 80 or not item.text:
        return item.summary or f"Reported by {item.publisher}; only the headline was available."
    head = " ".join(item.text.split()[:words])
    cut = max(head.rfind(". "), head.rfind(".\u201d"))
    return head[: cut + 1] if cut > 40 else head + "…"


def _distinct_by_publisher(story: Story) -> list[Item]:
    seen, out = set(), []
    for item in sorted(story.items, key=lambda i: i is not lead_item(story)):
        if item.publisher not in seen:
            seen.add(item.publisher)
            out.append(item)
    return out


def write_extractive(story: Story, numbers: Numbering) -> WrittenStory:
    lead = lead_item(story)
    body = [Segment(text=opening(lead), cites=[numbers.cite(lead)])]
    others = [i for i in _distinct_by_publisher(story) if i is not lead]
    for item in others[:5]:
        body.append(Segment(text=f"{item.publisher}: {item.title}", cites=[numbers.cite(item)]))
    return WrittenStory(headline=lead.title, body=body, grade=story.grade, sectors=list(story.sectors),
                        signals=story.signals, coverage=dict(story.coverage))


def validate_segment(raw: object, valid: set[int]) -> Segment | None:
    if isinstance(raw, str):
        raw = {"text": raw}
    if not isinstance(raw, dict) or not str(raw.get("text", "")).strip():
        return None
    claimed = raw.get("cites") or []
    if not isinstance(claimed, list):
        claimed = [claimed]
    cites: list[int] = []
    for c in claimed:
        try:
            n = int(c)
        except (TypeError, ValueError):
            continue
        if n in valid and n not in cites:
            cites.append(n)
    qualifier = raw.get("qualifier") or None
    if qualifier is not None:
        qualifier = str(qualifier).lower().strip()
        if qualifier not in QUALIFIERS:
            qualifier = "unverified"
    if claimed and not cites:
        qualifier = "citation removed"
    elif not cites and qualifier is None:
        qualifier = "uncited"
    return Segment(text=str(raw["text"]).strip(), cites=cites, qualifier=qualifier)


SYSTEM = """You are the editor of a personal newspaper. Write tight, neutral, newspaper-style copy.

Evidence: you are given numbered source items. Cite them by number in "cites".
- Every factual statement should cite the item numbers that support it.
- You MAY add context or claims the items do not support, but then set "qualifier" to
  "unverified" (not supported by the items), "disputed" (sources conflict), or "opinion".
- Never invent item numbers. Never invent quotes.
- Prefer primary records (government documents) and corroboration across publishers.
- Items marked "opinion piece" argue a position and "official statement" items speak for
  their issuer: attribute their claims ("X argues", "the governor's office says").

Reply with one JSON object and nothing else:
{
  "headline": "edition headline: the single most important development",
  "lede": {"text": "one solid opening paragraph for the whole edition", "cites": [1, 2]},
  "stories": [
    {"id": "S1", "headline": "story headline",
     "body": [{"text": "paragraph", "cites": [1], "qualifier": null}]}
  ]
}
Write 1-3 body paragraphs per story. Keep every story id you were given."""

ASK = """

This edition answers a reader's question: {question}
The headline and lede should answer it directly from the evidence: what is known, how
well sourced it is, and what remains unclear. Story copy should stay relevant to the
question; mention irrelevant items only if they change the answer."""


def _evidence(sections: list[tuple[str, list[Story]]], numbers: Numbering) -> tuple[str, dict[str, Story]]:
    lines, index = [], {}
    n = 0
    for title, stories in sections:
        lines.append(f"## {title}")
        for story in stories:
            n += 1
            sid = f"S{n}"
            index[sid] = story
            lines.append(f"### {sid} (sourcing: {story.grade})")
            for item in _distinct_by_publisher(story)[:6]:
                num = numbers.cite(item)
                when = item.published.strftime("%Y-%m-%d %H:%M UTC") if item.published else "undated"
                kind = item.kind
                form = (item.judgments.get("form") or {}).get("choice")
                if form in ("opinion", "analysis", "official") and \
                        (item.judgments["form"].get("probabilities") or {}).get(form, 0) >= 0.7:
                    kind += {"opinion": ", opinion piece", "analysis": ", analysis",
                             "official": ", official statement"}[form]
                lines.append(f"[{num}] {item.publisher} ({kind}, {when}): {item.title}\n    {item.summary}")
                if item.text:
                    lines.append("    Excerpt: " + " ".join(item.text.split()[:EXCERPT_WORDS]))
    return "\n".join(lines), index


def write_edition(
    title: str,
    name: str,
    plan: list[tuple[str, list[Story]]],
    model: ChatModel | None = None,
    now: datetime | None = None,
    question: str | None = None,
) -> Edition:
    """Write an edition from sections of ranked stories. `question` switches to ask mode."""
    now = now or datetime.now(UTC)
    numbers = Numbering()
    notes: list[str] = []
    written: dict[int, WrittenStory] = {}
    headline, lede = None, None
    writer = "extractive"

    if model is not None:
        evidence, index = _evidence(plan, numbers)
        try:
            system = SYSTEM + (ASK.format(question=question) if question else "")
            reply = parse_json(model.complete(system, f"Edition: {name}, {now:%A %B %d, %Y}\n\n{evidence}"))
            valid = numbers.valid
            for raw in reply.get("stories") or []:
                story = index.get(str(raw.get("id")))
                if story is None:
                    continue
                body = [s for s in (validate_segment(b, valid) for b in raw.get("body") or []) if s]
                if body and raw.get("headline"):
                    written[id(story)] = WrittenStory(str(raw["headline"]).strip(), body, story.grade,
                                                      list(story.sectors), story.signals, dict(story.coverage))
            if reply.get("headline"):
                headline = str(reply["headline"]).strip()
            lede = validate_segment(reply.get("lede"), valid)
            writer = model.name
            missing = sum(1 for _, ss in plan for s in ss if id(s) not in written)
            if missing:
                notes.append(f"{missing} stories fell back to extractive copy")
        except LLMError as exc:
            notes.append(f"LLM writer failed ({exc}); used extractive copy")

    sections = []
    for section_title, stories in plan:
        out = [written.get(id(s)) or write_extractive(s, numbers) for s in stories]
        if out:
            sections.append(Section(section_title, out))

    lead = None
    if headline is None or lede is None:
        # No edition-level copy from a model: promote the first story to the front page.
        first_section = next((sec for sec in sections if sec.stories), None)
        if first_section:
            lead = first_section.stories.pop(0)
            headline, lede = lead.headline, lead.body[0]
            lead.body = lead.body[1:]
            sections = [sec for sec in sections if sec.stories]
        else:
            headline = "No news in this window"
            lede = Segment(text="No items were collected for this edition.", qualifier="uncited")

    lede, sections, lead, citations = _renumber(lede, sections, lead, numbers.citations())
    return Edition(title=title, name=name, created=now, headline=headline, lede=lede,
                   sections=sections, citations=citations, writer=writer, notes=notes, lead=lead,
                   question=question)


def _renumber(lede: Segment, sections: list[Section], lead: WrittenStory | None, cites: list[Citation]):
    """Number citations 1..n in reading order and drop any that went unused."""
    by_old = {c.number: c.item for c in cites}
    mapping: dict[int, int] = {}

    def remap(seg: Segment) -> Segment:
        new = []
        for n in seg.cites:
            if n not in mapping:
                mapping[n] = len(mapping) + 1
            new.append(mapping[n])
        return Segment(seg.text, new, seg.qualifier)

    lede = remap(lede)
    if lead:
        lead.body = [remap(s) for s in lead.body]
    for sec in sections:
        for ws in sec.stories:
            ws.body = [remap(s) for s in ws.body]
    return lede, sections, lead, [Citation(new, by_old[old]) for old, new in sorted(mapping.items(), key=lambda kv: kv[1])]
