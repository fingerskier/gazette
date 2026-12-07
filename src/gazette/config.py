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

SOURCE_KINDS = ("rss", "federal_register")
ITEM_KINDS = ("news", "primary", "community", "reference")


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

    @property
    def general(self) -> bool:
        """General sources feed the top/trending page."""
        return "general" in self.tags


@dataclass
class Sector:
    name: str
    keywords: list[str]
    tags: list[str] = field(default_factory=list)  # sources tagged with these always count


@dataclass
class EditionSpec:
    name: str
    title: str = "The Gazette"
    window_hours: int = 18
    top: int = 6
    per_sector: int = 4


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
class Profile:
    sectors: list[Sector]
    editions: dict[str, EditionSpec]
    sinks: list[Sink]
    llm: LLMConfig | None
    search: SearchConfig = field(default_factory=SearchConfig)
    archive: Archive | None = None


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
    if src.kind == "rss" and not src.url:
        raise ConfigError(f"source {src.id}: rss needs a url")
    if src.secret and not src.private:
        src.private = True  # anything needing a credential is private by definition
    return src


def load_sources(home: Path) -> list[Source]:
    data = _read_yaml(home / "sources.yaml")
    sources = [parse_source(r) for r in data.get("sources") or []]
    ids = [s.id for s in sources]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ConfigError(f"duplicate source ids: {sorted(dupes)}")
    return sources


def load_profile(home: Path) -> Profile:
    data = _read_yaml(home / "profile.yaml")
    sectors = [Sector(**s) for s in data.get("sectors") or []]
    editions = {
        name: EditionSpec(name=name, **(spec or {}))
        for name, spec in (data.get("editions") or {"daily": {}}).items()
    }
    sinks = [Sink(**s) for s in data.get("sinks") or []]
    llm_raw = data.get("llm")
    llm = LLMConfig(**llm_raw) if llm_raw else None
    search = SearchConfig(**(data.get("search") or {}))
    unknown = set(search.providers) - set(SEARCH_PROVIDERS)
    if unknown:
        raise ConfigError(f"unknown search providers {sorted(unknown)} (have {SEARCH_PROVIDERS})")
    archive = Archive(**data["archive"]) if data.get("archive") else None
    return Profile(sectors=sectors, editions=editions, sinks=sinks, llm=llm, search=search, archive=archive)


def load(home: Path) -> Config:
    return Config(home=home, sources=load_sources(home), profile=load_profile(home))


def save_sources(home: Path, sources: list[Source]) -> None:
    rows = []
    for s in sources:
        row: dict[str, Any] = {"id": s.id, "kind": s.kind}
        defaults = Source(id="", kind="")
        for key in ("name", "url", "tags", "item_kind", "params", "secret", "headers", "private", "enabled"):
            value = getattr(s, key)
            if value != getattr(defaults, key):
                row[key] = value
        rows.append(row)
    path = home / "sources.yaml"
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump({"sources": rows}, sort_keys=False, allow_unicode=True), encoding="utf-8")
    tmp.replace(path)
