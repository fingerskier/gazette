"""Group items into stories, then pick the front page and the sector pages.

Front page = top/trending: stories from general sources ranked by how many
independent publishers carry them. Sector pages = stories matching a sector's
keywords (or from sources tagged for that sector), excluding front-page stories.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from .config import Config, EditionSpec, Sector
from .models import Item, Story

_WORD = re.compile(r"[a-z0-9][a-z0-9'\-]+")
STOP = set("""
a an and are as at be been but by for from has have he her his how in into is it its
just more new not of on or our over says said she than that the their them there they
this to up was we were what when where which who why will with would you your after
amid about against again all also back before being can could did does down first get
here if may most much no now only other out own same should so some still such then
these those through under very while us u.s news live latest update updates video watch
""".split())


SUFFIXES = ("ing", "ers", "ed", "es", "er", "s")


def stem(word: str) -> str:
    """Crude suffix stripping so flood/floods/flooding/flooded compare equal."""
    for suffix in SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def tokens(text: str) -> set[str]:
    words = (w.strip("'-") for w in _WORD.findall(text.lower()))
    return {stem(w) for w in words if w not in STOP and len(w) > 2}


def _signature(item: Item, boilerplate: set[str] = frozenset()) -> set[str]:
    lead = " ".join(item.summary.split()[:25])
    return (tokens(item.title) | tokens(lead)) - boilerplate


def source_boilerplate(items: list[Item], share: float = 0.3, min_items: int = 5) -> dict[str, set[str]]:
    """Tokens that recur across a large share of one source's items (feed boilerplate such
    as "Comments URL" or "Read more") say nothing about the story; drop them per source."""
    by_source: dict[str, list[set[str]]] = {}
    for item in items:
        by_source.setdefault(item.source_id, []).append(_signature(item))
    noise: dict[str, set[str]] = {}
    for sid, sigs in by_source.items():
        if len(sigs) < min_items:
            continue
        counts: dict[str, int] = {}
        for sig in sigs:
            for t in sig:
                counts[t] = counts.get(t, 0) + 1
        noise[sid] = {t for t, n in counts.items() if n / len(sigs) > share}
    return noise


def similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def cluster(items: list[Item], threshold: float = 0.42, min_shared: int = 3) -> list[Story]:
    """Greedy clustering: an item joins the story holding its most similar member.

    Similarity is the overlap coefficient of title + lead tokens, and at least
    `min_shared` distinctive tokens must coincide so short generic titles do not merge.
    """
    noise = source_boilerplate(items)
    stories: list[tuple[list[set[str]], Story]] = []
    for item in items:
        sig = _signature(item, noise.get(item.source_id, set()))
        best, best_score = None, 0.0
        for idx, (members, _story) in enumerate(stories):
            for m in members:
                if len(sig & m) < min_shared:
                    continue
                score = similarity(sig, m)
                if score > best_score:
                    best, best_score = idx, score
        if best is not None and best_score >= threshold:
            members, story = stories[best]
            members.append(sig)
            story.items.append(item)
        else:
            stories.append(([sig], Story(items=[item])))
    return [s for _, s in stories]


def _keyword_hits(sector: Sector, item: Item) -> int:
    hay = f"{item.title} {item.summary}".lower()
    return sum(1 for kw in sector.keywords if re.search(rf"\b{re.escape(kw.lower())}\b", hay))


def tag_sectors(stories: list[Story], config: Config) -> None:
    """A story joins a beat when the classifier says it is about the beat; stories it did not
    judge (no classifier, private items) fall back to keyword and source-tag matching."""
    from .judge import beat_score

    tags_by_source = {s.id: set(s.tags) for s in config.sources}
    for story in stories:
        for sector in config.profile.sectors:
            judged = beat_score(story, sector)
            if judged is not None:
                if judged >= BEAT_THRESHOLD:
                    story.sectors.append(sector.name)
                continue
            hit = any(_keyword_hits(sector, i) for i in story.items)
            # A local or trade outlet carrying wire copy shouldn't pull a national story into
            # its sector: tags count only when most of the coverage comes from that sector.
            tagged = sum(bool(tags_by_source.get(i.source_id, set()) & set(sector.tags)) for i in story.items)
            if hit or tagged * 2 > len(story.items):
                story.sectors.append(sector.name)


BEAT_THRESHOLD = 0.5  # mean probability, across a story's judged items, that it is about the beat


def _recency(story: Story) -> float:
    latest = story.latest
    return latest.timestamp() if latest else 0.0


def front_page(stories: list[Story], config: Config, spec: EditionSpec) -> list[Story]:
    general = {s.id for s in config.sources if s.general}
    candidates = [s for s in stories if any(i.source_id in general for i in s.items)]
    candidates.sort(
        key=lambda s: (len({i.publisher for i in s.items if i.source_id in general}), _recency(s)),
        reverse=True,
    )
    return candidates[: spec.top]


def sector_pages(
    stories: list[Story], config: Config, spec: EditionSpec, exclude: list[Story]
) -> dict[str, list[Story]]:
    from .judge import beat_score

    used = {id(s) for s in exclude}
    pages: dict[str, list[Story]] = {}
    for sector in config.profile.sectors:
        matches = [s for s in stories if sector.name in s.sectors and id(s) not in used]
        def rank(s: Story, sector: Sector = sector) -> tuple:
            judged = beat_score(s, sector)
            if judged is not None:  # clearly on the beat first, then breadth of coverage
                return (judged >= 0.8, len(s.publishers), judged, _recency(s))
            hits = sum(_keyword_hits(sector, i) for i in s.items)
            return (hits > 0, len(s.publishers), hits, _recency(s))

        matches.sort(key=rank, reverse=True)
        chosen = matches[: spec.per_sector]
        used.update(id(s) for s in chosen)
        if chosen:
            pages[sector.name] = chosen
    return pages


def coverage(stories: list[Story], config: Config) -> None:
    """Count, per story, how many distinct publishers of each outlet lean carried it."""
    lean = {s.id: s.lean for s in config.sources if s.lean}
    for story in stories:
        seen: dict[str, str] = {}
        for item in story.items:
            if item.source_id in lean:
                seen.setdefault(item.publisher, lean[item.source_id])
        story.coverage = {}
        for value in seen.values():
            story.coverage[value] = story.coverage.get(value, 0) + 1


def collate(items: list[Item], config: Config, spec: EditionSpec) -> tuple[list[Story], dict[str, list[Story]]]:
    items = sorted(items, key=lambda i: i.published or datetime.min.replace(tzinfo=UTC), reverse=True)
    stories = cluster(items)
    tag_sectors(stories, config)
    coverage(stories, config)
    top = front_page(stories, config, spec)
    return top, sector_pages(stories, config, spec, exclude=top)
