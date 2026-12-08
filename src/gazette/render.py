"""Render editions to HTML and Markdown, and deliver them to sinks."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, PackageLoader, select_autoescape

from .config import Sink
from .judge import TONE_LABELS
from .models import Edition, WrittenStory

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

    @property
    def cited(self) -> dict:
        """Citation number -> item, so synopsis citations can link straight to the article."""
        return {c.number: c.item for c in self.e.citations}

    @property
    def stories(self) -> list[WrittenStory]:
        lead = [self.e.lead] if self.e.lead else []
        return lead + [st for sec in self.e.sections for st in sec.stories]

    @property
    def glance(self) -> dict | None:
        """Edition-wide tallies of the classifier's signals, for the at-a-glance strip."""
        sigs = [st.signals for st in self.stories if st.signals is not None]
        if not sigs:
            return None
        topics: dict[str, int] = {}
        for sg in sigs:
            topics[sg.topic or "unclear"] = topics.get(sg.topic or "unclear", 0) + 1
        tones = [0] * 5
        for sg in sigs:
            if sg.tone is not None:
                tones[min(4, max(0, round(sg.tone)))] += 1
        frames: dict[str, int] = {}
        for sg in sigs:
            for f in sg.frames:
                frames[f] = frames.get(f, 0) + 1
        return {
            "n": len(sigs),
            "topics": sorted(topics.items(), key=lambda kv: (kv[0] == "unclear", -kv[1])),
            "tones": list(zip(TONE_LABELS, tones)),
            "toned": sum(tones),
            "partisan": sum(1 for sg in sigs if sg.is_partisan),
            "frames": sorted(frames.items(), key=lambda kv: -kv[1]),
        }


def render(edition: Edition, fmt: str) -> str:
    base = "synopsis" if edition.style == "synopsis" else "edition"
    template = _env.get_template(f"{base}.{fmt}.j2")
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
