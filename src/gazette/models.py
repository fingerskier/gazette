from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

if TYPE_CHECKING:
    from .judge import Signals

TRACKING_PREFIXES = ("utm_", "fbclid", "gclid", "mc_", "cmpid", "ocid", "at_")


def normalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    query = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(TRACKING_PREFIXES)
    ]
    host = parts.netloc.lower().removeprefix("www.")
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(("https" if parts.scheme in ("http", "https") else parts.scheme,
                       host, path, urlencode(query), ""))


def item_id(url: str) -> str:
    return hashlib.sha256(normalize_url(url).encode()).hexdigest()[:16]


@dataclass
class Item:
    """One fetched piece of content from one source."""

    source_id: str
    url: str
    title: str
    summary: str
    publisher: str
    published: datetime | None
    kind: str = "news"  # news | primary (official record) | community | reference | research | data
    private: bool = False
    id: str = ""
    text: str = ""  # extracted article text, when fetched
    judgments: dict = field(default_factory=dict, repr=False, compare=False)  # classifier answers by question

    def __post_init__(self) -> None:
        if not self.id:
            self.id = item_id(self.url)


@dataclass
class Story:
    """A cluster of items about the same thing."""

    items: list[Item]
    sectors: list[str] = field(default_factory=list)
    signals: Signals | None = None  # set when the classifier ran
    coverage: dict[str, int] = field(default_factory=dict)  # outlet lean -> publishers covering it

    @property
    def publishers(self) -> set[str]:
        return {i.publisher for i in self.items}

    @property
    def latest(self) -> datetime | None:
        dates = [i.published for i in self.items if i.published]
        return max(dates) if dates else None

    @property
    def grade(self) -> str:
        """Sourcing grade shown to the reader."""
        if any(i.kind == "primary" for i in self.items):
            return "primary record"
        for kind in ("reference", "research", "data"):
            if all(i.kind == kind for i in self.items):
                return kind
        if len(self.publishers) >= 2:
            return "corroborated"
        if any(i.kind == "community" for i in self.items):
            return "community report"
        return "single source"


@dataclass
class Segment:
    """A sentence or paragraph of written copy with its citations."""

    text: str
    cites: list[int] = field(default_factory=list)  # citation numbers, 1-based
    qualifier: str | None = None  # unverified | disputed | opinion | uncited | citation removed


@dataclass
class WrittenStory:
    headline: str
    body: list[Segment]
    grade: str
    sectors: list[str] = field(default_factory=list)
    signals: Signals | None = None
    coverage: dict[str, int] = field(default_factory=dict)
    links: list[Item] = field(default_factory=list)  # the articles themselves, one per publisher

    @property
    def one_sided(self) -> str | None:
        """'left' or 'right' when at least three rated outlets covered it, all on one side."""
        left = self.coverage.get("left", 0) + self.coverage.get("lean-left", 0)
        right = self.coverage.get("right", 0) + self.coverage.get("lean-right", 0)
        if left + right + self.coverage.get("center", 0) < 3:
            return None
        if left and not right and not self.coverage.get("center"):
            return "left"
        if right and not left and not self.coverage.get("center"):
            return "right"
        return None


@dataclass
class Section:
    title: str
    stories: list[WrittenStory]


@dataclass
class Citation:
    number: int
    item: Item


@dataclass
class Edition:
    title: str
    name: str
    created: datetime
    headline: str
    lede: Segment
    sections: list[Section]
    citations: list[Citation]
    writer: str  # "extractive" or the LLM model name
    lead: WrittenStory | None = None  # extractive editions promote the top story to the front
    question: str | None = None  # set for ask-mode reports
    source_errors: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    style: str = "full"  # full | synopsis
