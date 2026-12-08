"""Edit the user's config files in place.

The YAML files stay the source of truth. Edits go through ruamel's round-trip mode so
comments, ordering and inline style survive, and every save is validated by the same
parser the engine uses before it replaces the file.
"""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from . import history, config as cfg

SECRET_REF = re.compile(r"^env:[A-Za-z_][A-Za-z0-9_]*$")
SOURCE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
LLM_CONNECTION_FIELDS = ("backend", "provider", "model", "base_url", "api_key")
EDITABLE_SOURCE_FIELDS = ("name", "url", "tags", "item_kind", "secret", "private", "enabled", "params", "headers",
                          "classify", "lean")


def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096  # one source per line; never re-wrap inline entries
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def _flow(value: Any) -> Any:
    """Inline style for short lists and maps, matching how the example files are written."""
    if isinstance(value, list):
        seq = CommentedSeq(value)
        seq.fa.set_flow_style()
        return seq
    if isinstance(value, dict):
        m = CommentedMap((k, _flow(v)) for k, v in value.items())
        m.fa.set_flow_style()
        return m
    return value


def check_secret_ref(ref: str | None) -> None:
    if ref and not SECRET_REF.match(ref):
        raise cfg.ConfigError("a secret must be a reference such as env:MY_TOKEN, never the value itself")


def _set_key(m: CommentedMap, key: str, value: Any) -> None:
    """Set a key; a new one goes last and takes over comments that trailed the old last key.

    ruamel attaches a comment block that follows a mapping to its last key, so a key appended
    naively would be written below those comments (below, say, the next section's heading).
    """
    keys = list(m.keys())
    m[key] = value
    if key in keys or not keys:
        return
    last = keys[-1]
    tokens = m.ca.items.get(last)
    if tokens and len(tokens) > 2 and tokens[2] is not None:
        m.ca.items[key] = [None, None, tokens[2], None]
        tokens[2] = None


class Editor:
    """Load both config files, change them, and save only if the result is valid."""

    def __init__(self, home: Path):
        self.home = home
        self.y = _yaml()
        self.sources_doc = self._load("sources.yaml", CommentedMap(sources=CommentedSeq()))
        self.profile_doc = self._load("profile.yaml", CommentedMap())
        if self.sources_doc.get("sources") is None:
            self.sources_doc["sources"] = CommentedSeq()

    def _load(self, name: str, default: CommentedMap) -> CommentedMap:
        path = self.home / name
        if not path.exists():
            return default
        doc = self.y.load(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, CommentedMap) else default

    # --- sources ------------------------------------------------------------------------

    @property
    def sources(self) -> CommentedSeq:
        return self.sources_doc["sources"]

    def _source(self, source_id: str) -> CommentedMap:
        for row in self.sources:
            if row.get("id") == source_id:
                return row
        raise KeyError(f"no source {source_id!r}")

    def add_source(self, row: dict[str, Any]) -> None:
        sid = row.get("id", "")
        if not SOURCE_ID.match(sid):
            raise cfg.ConfigError("source id must be lowercase letters, digits and dashes")
        if any(r.get("id") == sid for r in self.sources):
            raise cfg.ConfigError(f"source id {sid!r} already exists")
        check_secret_ref(row.get("secret"))
        clean = {k: v for k, v in row.items() if v not in (None, "", [], {}, False) or k == "enabled"}
        if clean.get("enabled") is True:
            del clean["enabled"]
        self.sources.append(_flow(clean))

    def update_source(self, source_id: str, changes: dict[str, Any]) -> None:
        row = self._source(source_id)
        for key, value in changes.items():
            if key not in EDITABLE_SOURCE_FIELDS:
                raise cfg.ConfigError(f"cannot change source field {key!r}")
            if key == "secret":
                check_secret_ref(value)
            default = getattr(cfg.Source(id="", kind=""), key)
            if value is None or value == default:
                row.pop(key, None)  # keep the file minimal: defaults are implied
            else:
                row[key] = _flow(value) if isinstance(value, (list, dict)) else value

    def remove_source(self, source_id: str) -> None:
        self.sources.remove(self._source(source_id))

    def replace_sources(self, rows: list[dict[str, Any]]) -> None:
        """Make the list match rows, editing surviving entries so their comments stay put."""
        existing = {r.get("id"): r for r in self.sources}
        new = CommentedSeq()
        for row in rows:
            old = existing.get(row["id"])
            if old is None:
                new.append(_flow(row))
                continue
            for key in list(old):
                if key not in row:
                    del old[key]
            for key, value in row.items():
                if old.get(key) != value:
                    old[key] = _flow(value) if isinstance(value, (list, dict)) else value
            new.append(old)
        # Carry over comments attached to the old sequence (section headings between entries).
        new.ca.items.update({i: c for i, c in self.sources.ca.items.items() if i < len(new)})
        self.sources_doc["sources"] = new

    # --- profile ------------------------------------------------------------------------

    def set_sectors(self, sectors: list[dict[str, Any]]) -> None:
        old = {s.get("name"): s for s in self.profile_doc.get("sectors") or []}
        seq = CommentedSeq()
        for s in sectors:
            name = str(s.get("name", "")).strip()
            if not name:
                raise cfg.ConfigError("every sector needs a name")
            m = old.get(name, CommentedMap())
            m["name"] = name
            m["tags"] = _flow(list(dict.fromkeys(s.get("tags") or [])))
            m["keywords"] = _flow(list(dict.fromkeys(k.strip() for k in s.get("keywords") or [] if k.strip())))
            if "description" in s:
                desc = str(s.get("description") or "").strip()
                if desc:
                    m["description"] = desc
                else:
                    m.pop("description", None)
            seq.append(m)
        self.profile_doc["sectors"] = seq

    def set_edition(self, name: str, spec: dict[str, Any]) -> None:
        if not re.match(r"^[a-z0-9][a-z0-9-]*$", name):
            raise cfg.ConfigError("edition names are lowercase letters, digits and dashes")
        editions = self.profile_doc.setdefault("editions", CommentedMap())
        m = editions.get(name) or CommentedMap()
        for key in ("title", "window_hours", "top", "per_sector", "style"):
            if key in spec:
                _set_key(m, key, spec[key])
        editions[name] = m

    def remove_edition(self, name: str) -> None:
        editions = self.profile_doc.get("editions") or {}
        if name not in editions:
            raise KeyError(f"no edition {name!r}")
        if len(editions) == 1:
            raise cfg.ConfigError("keep at least one edition")
        del editions[name]

    def set_archive(self, path: str | None) -> None:
        if not path:
            self.profile_doc.pop("archive", None)
            return
        m = self.profile_doc.get("archive") or CommentedMap()
        m["path"] = path
        self.profile_doc["archive"] = m

    def set_llm(self, llm: dict[str, Any] | None) -> None:
        if not llm:
            self.profile_doc.pop("llm", None)
            return
        check_secret_ref(llm.get("api_key"))
        m = self.profile_doc.get("llm") or CommentedMap()
        for key in LLM_CONNECTION_FIELDS:  # tuning fields (timeout, max_tokens) are kept
            if key not in llm:
                m.pop(key, None)
        for key, value in llm.items():
            if value in (None, ""):
                m.pop(key, None)
            else:
                m[key] = value
        self.profile_doc["llm"] = m

    # --- persistence --------------------------------------------------------------------

    def _dump(self, doc: CommentedMap) -> str:
        buf = io.StringIO()
        self.y.dump(doc, buf)
        return buf.getvalue()

    def save(self) -> cfg.Config:
        """Validate both files with the engine's parser, then replace them atomically."""
        texts = {"sources.yaml": self._dump(self.sources_doc), "profile.yaml": self._dump(self.profile_doc)}
        sources = cfg.parse_sources(yaml.safe_load(texts["sources.yaml"]) or {})
        profile = cfg.parse_profile(yaml.safe_load(texts["profile.yaml"]) or {})
        before: dict[str, Any] = {}
        for name, text in texts.items():
            path = self.home / name
            before[name] = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
            if before[name] == yaml.safe_load(text):
                continue  # same data: leave the file (and its hand formatting) alone
            tmp = path.with_suffix(".yaml.tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(path)
        summary = history.describe(before["sources.yaml"], yaml.safe_load(texts["sources.yaml"]),
                                   before["profile.yaml"], yaml.safe_load(texts["profile.yaml"]))
        history.record(self.home, summary)
        return cfg.Config(home=self.home, sources=sources, profile=profile)
