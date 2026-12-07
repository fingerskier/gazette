"""Render editions to HTML and Markdown, and deliver them to sinks."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, PackageLoader, select_autoescape

from .config import Sink
from .models import Edition

_env = Environment(
    loader=PackageLoader("gazette", "templates"),
    autoescape=select_autoescape(["html.j2"]),
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


@dataclass
class _View:
    """Edition plus presentation-only fields."""

    e: Edition

    def __getattr__(self, name):
        return getattr(self.e, name)

    @property
    def created_local(self) -> str:
        return self.e.created.astimezone().strftime("%A, %B %d, %Y · %I:%M %p %Z")


def render(edition: Edition, fmt: str) -> str:
    template = _env.get_template(f"edition.{fmt}.j2")
    return template.render(e=_View(edition))


def slug(text: str, limit: int = 60) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:limit].rstrip("-") or "edition"


def filename(edition: Edition, fmt: str) -> str:
    stamp = edition.created.astimezone().strftime("%Y-%m-%d-%H%M")
    return f"{stamp}-{edition.name}-{slug(edition.headline, 40)}.{fmt}"


def deliver(edition: Edition, sinks: list[Sink], fallback_dir: Path) -> list[Path]:
    """Write each requested format to each sink. With no sinks, write to fallback_dir."""
    targets = sinks or [Sink(kind="dir", path=str(fallback_dir))]
    written = []
    for sink in targets:
        if sink.kind != "dir":
            raise ValueError(f"unsupported sink kind {sink.kind!r}")
        out = Path(sink.path).expanduser()
        out.mkdir(parents=True, exist_ok=True)
        for fmt in sink.formats:
            path = out / filename(edition, fmt)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(render(edition, fmt), encoding="utf-8")
            tmp.replace(path)
            written.append(path)
    return written
