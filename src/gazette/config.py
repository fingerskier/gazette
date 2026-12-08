"""User configuration: two YAML files in the user directory.

    sources.yaml   what to read
    profile.yaml   what you care about, editions, where output goes, which LLM

Config files are the source of truth; the settings page edits them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

FEED_KINDS = ("rss", "federal_register")  # polled for every edition
SEARCH_KINDS = ("wordpress", "socrata", "openalex", "doaj", "arxiv", "govinfo", "regulations", "openstates",
                "legiscan", "fred", "courtlistener", "guardian")  # queried live by ask mode, never polled
SOURCE_KINDS = FEED_KINDS + SEARCH_KINDS
ITEM_KINDS = ("news", "primary", "community", "reference", "research", "data")
# What briefs print. Research, data and reference items support ask-mode reports instead.
NEWS_KINDS = ("news", "primary", "community")
SEARCH_ITEM_KINDS = {"wordpress": "research", "socrata": "data", "openalex": "research", "doaj": "research",
                     "arxiv": "research", "govinfo": "primary", "regulations": "primary", "openstates": "primary",
                     "legiscan": "primary", "fred": "data", "courtlistener": "primary", "guardian": "news"}
KEYED_SEARCH_KINDS = ("govinfo", "regulations", "openstates", "legiscan", "fred", "courtlistener", "guardian")
STYLES = ("synopsis", "full")  # one-page TLDR with links, or the full newspaper
# Outlet lean on the US left-right axis, as media-bias raters describe outlets. Optional and
# approximate; describes the outlet, never a single article.
LEANS = ("left", "lean-left", "center", "lean-right", "right")


class ConfigError(ValueError):
    pass


@dataclass
class Source:
    id: str
    kind: str
    url: str = ""
    name: str = ""
    tags: list[str] = field(default_factory=list)
    item_kind: str = "news"
    params: dict[str, Any] = field(default_factory=dict)
    secret: str | None = None  # credential reference, e.g. env:NAME
    headers: dict[str, str] = field(default_factory=dict)
    private: bool = False
    enabled: bool = True
    classify: bool | None = None  # send items to the classifier; private sources default to no
    lean: str = ""  # one of LEANS, or empty when the axis does not apply (wire, world, trade, government)

    @property
    def general(self) -> bool:
        """General sources feed the top/trending page."""
        return "general" in self.tags


@dataclass
class Sector:
    name: str
    keywords: list[str]
    tags: list[str] = field(default_factory=list)  # sources tagged with these always count
    description: str = ""  # what belongs on this beat, in words; helps the classifier


@dataclass
class EditionSpec:
    name: str
    title: str = "The Gazette"
    window_hours: int = 18
    top: int = 6
    per_sector: int = 4
    style: str = "synopsis"  # one of STYLES


@dataclass
class Sink:
    kind: str  # dir
    path: str
    formats: list[str] = field(default_factory=lambda: ["html", "md"])


@dataclass
class LLMConfig:
    """The writer model.

    backend "openai": any OpenAI-compatible endpoint at base_url (api_key is a credential
    reference such as env:NAME). backend "hermes": borrow a provider already signed in to
    Hermes Agent (anthropic, openai-codex, xai-oauth, ...); gazette never sees the credential.
    """

    model: str
    backend: str = "openai"
    base_url: str | None = None
    api_key: str | None = None  # credential reference
    provider: str | None = None  # hermes backend: Hermes provider name
    timeout: float = 180.0
    max_tokens: int = 8000

    def __post_init__(self) -> None:
        if self.backend not in LLM_BACKENDS:
            raise ConfigError(f"llm.backend must be one of {LLM_BACKENDS}, not {self.backend!r}")
        if self.backend == "openai" and not self.base_url:
            raise ConfigError("llm.base_url is required for the openai backend")
        if self.backend == "hermes" and not self.provider:
            raise ConfigError("llm.provider is required for the hermes backend (e.g. anthropic)")


LLM_BACKENDS = ("openai", "hermes")


SEARCH_PROVIDERS = ("bing_news", "google_news", "wikipedia", "federal_register", "hacker_news", "store")


@dataclass
class SearchConfig:
    """Ask mode: where to search and how deep to go."""

    providers: list[str] = field(default_factory=lambda: list(SEARCH_PROVIDERS))
    per_provider: int = 15
    extract: int = 12  # how many articles to fetch full text for
    followups: int = 3  # follow-up queries the model may propose (0 disables)
    max_stories: int = 10


@dataclass
class Archive:
    """Where topic aggregates (raw collected data) are saved, e.g. a knowledge base folder."""

    path: str
    index: str | None = "README.md"  # a Markdown index that gets a link per saved aggregate


@dataclass
class Classify:
    """Item judgments by a TypeSafe System One model (Jev).

    Each item is judged once per question; answers are stored and reused. Items from
    private sources are only sent when the source sets `classify: true`.
    """

    api_key: str = "env:TYPESAFE_API_KEY"  # credential reference
    model: str = "jev-1.14.0"
    enabled: bool = True
    frames: bool = True  # value frames for partisan stories (reads article text)
    workers: int = 6
    timeout: float = 30


@dataclass
class Profile:
    sectors: list[Sector]
    editions: dict[str, EditionSpec]
    sinks: list[Sink]
    llm: LLMConfig | None
    search: SearchConfig = field(default_factory=SearchConfig)
    archive: Archive | None = None
    classify: Classify | None = None


@dataclass
class Config:
    home: Path
    sources: list[Source]
    profile: Profile

    def source(self, source_id: str) -> Source:
        for s in self.sources:
            if s.id == source_id:
                return s
        raise KeyError(source_id)


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"missing {path}; run `gazette init`")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping")
    return data


def parse_source(raw: dict[str, Any]) -> Source:
    try:
        src = Source(**raw)
    except TypeError as exc:
        raise ConfigError(f"bad source {raw.get('id', raw)!r}: {exc}") from exc
    if src.kind not in SOURCE_KINDS:
        raise ConfigError(f"source {src.id}: unknown kind {src.kind!r} (one of {SOURCE_KINDS})")
    if src.item_kind not in ITEM_KINDS:
        raise ConfigError(f"source {src.id}: item_kind must be one of {ITEM_KINDS}")
    if src.lean and src.lean not in LEANS:
        raise ConfigError(f"source {src.id}: lean must be one of {LEANS} or empty")
    if src.kind in ("rss", "wordpress", "socrata") and not src.url:
        raise ConfigError(f"source {src.id}: {src.kind} needs a url")
    if src.kind in KEYED_SEARCH_KINDS and not src.secret:
        raise ConfigError(f"source {src.id}: {src.kind} needs an API key (secret: env:NAME)")
    if src.kind in SEARCH_KINDS and "item_kind" not in raw:
        src.item_kind = SEARCH_ITEM_KINDS[src.kind]  # a news site's search can still say item_kind: news
    if src.secret and "private" not in raw:
        src.private = True  # needing a credential means private unless declared public (e.g. a public-records API)
    return src


def load_sources(home: Path) -> list[Source]:
    return parse_sources(_read_yaml(home / "sources.yaml"))


def parse_sources(data: dict[str, Any]) -> list[Source]:
    sources = [parse_source(dict(r)) for r in data.get("sources") or []]
    ids = [s.id for s in sources]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ConfigError(f"duplicate source ids: {sorted(dupes)}")
    return sources


def load_profile(home: Path) -> Profile:
    return parse_profile(_read_yaml(home / "profile.yaml"))


def _build(kind: type, raw: Any, what: str):
    try:
        return kind(**raw)
    except TypeError as exc:
        raise ConfigError(f"bad {what}: {exc}") from exc


def parse_profile(data: dict[str, Any]) -> Profile:
    sectors = [_build(Sector, s, "sector") for s in data.get("sectors") or []]
    names = [s.name for s in sectors]
    if len(set(names)) != len(names):
        raise ConfigError("sector names must be unique")
    editions = {
        name: _build(EditionSpec, {"name": name, **(spec or {})}, f"edition {name}")
        for name, spec in (data.get("editions") or {"daily": {}}).items()
    }
    for spec in editions.values():
        if spec.style not in STYLES:
            raise ConfigError(f"edition {spec.name}: style must be one of {STYLES}")
    sinks = [_build(Sink, s, "sink") for s in data.get("sinks") or []]
    llm_raw = data.get("llm")
    llm = _build(LLMConfig, llm_raw, "llm") if llm_raw else None
    search = _build(SearchConfig, data.get("search") or {}, "search")
    unknown = set(search.providers) - set(SEARCH_PROVIDERS)
    if unknown:
        raise ConfigError(f"unknown search providers {sorted(unknown)} (have {SEARCH_PROVIDERS})")
    archive = _build(Archive, data["archive"], "archive") if data.get("archive") else None
    classify_raw = data.get("classify")
    classify = _build(Classify, {} if classify_raw is True else classify_raw, "classify") if classify_raw else None
    return Profile(sectors=sectors, editions=editions, sinks=sinks, llm=llm, search=search, archive=archive,
                   classify=classify)


def load(home: Path) -> Config:
    from . import credentials
    credentials.load_file(home)
    return Config(home=home, sources=load_sources(home), profile=load_profile(home))


def save_sources(home: Path, sources: list[Source]) -> None:
    """Rewrite sources.yaml from Source objects, keeping comments on entries that survive."""
    from .settings import Editor

    ed = Editor(home)
    ed.replace_sources([source_row(s) for s in sources])
    ed.save()


def source_row(s: Source) -> dict[str, Any]:
    """A source as it is written in sources.yaml: only the fields that differ from defaults."""
    row: dict[str, Any] = {"id": s.id, "kind": s.kind}
    defaults = Source(id="", kind="")
    for key in ("name", "url", "tags", "item_kind", "params", "secret", "headers", "private", "enabled", "classify", "lean"):
        value = getattr(s, key)
        default = SEARCH_ITEM_KINDS[s.kind] if key == "item_kind" and s.kind in SEARCH_KINDS \
            else getattr(defaults, key)
        if value != default:
            row[key] = value
    return row
