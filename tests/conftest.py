from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

NOW = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)


def rss(title: str, entries: list[tuple[str, str, str, str]]) -> str:
    """entries: (title, link, description, rfc822 date)"""
    items = "".join(
        f"<item><title>{t}</title><link>{l}</link><description>{d}</description><pubDate>{p}</pubDate></item>"
        for t, l, d, p in entries
    )
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>{title}</title>{items}</channel></rss>'


FEEDS = {
    "https://alpha.test/rss": rss("Alpha News", [
        ("Senate passes sweeping semiconductor export control bill",
         "https://alpha.test/chips?utm_source=rss",
         "The Senate voted 71-29 to tighten semiconductor export controls on advanced chips.",
         "Mon, 07 Dec 2026 15:00:00 GMT"),
        ("Local bakery wins regional award", "https://alpha.test/bakery",
         "A small bakery took home first prize.", "Mon, 07 Dec 2026 14:00:00 GMT"),
    ]),
    "https://beta.test/feed": rss("Beta Wire", [
        ("Semiconductor export control bill clears Senate in bipartisan vote",
         "https://beta.test/senate-chips",
         "Senators approved semiconductor export controls covering advanced chips, 71-29.",
         "Mon, 07 Dec 2026 15:30:00 GMT"),
        ("Old story outside window", "https://beta.test/old", "Stale.", "Mon, 30 Nov 2026 10:00:00 GMT"),
    ]),
    "https://tech.test/rss": rss("Tech Daily", [
        ("New AI model tops coding benchmark", "https://tech.test/ai-model",
         "An AI lab released a model that leads a software engineering benchmark.",
         "Mon, 07 Dec 2026 12:00:00 GMT"),
    ]),
}

FEDREG = {
    "results": [{
        "title": "Medical Device Classification: Vibration Therapy Devices",
        "abstract": "The FDA is classifying vibration therapy devices into class II.",
        "html_url": "https://www.federalregister.gov/documents/2026/12/07/x/medical-device",
        "publication_date": "2026-12-07",
        "agencies": [{"name": "Food and Drug Administration"}],
        "type": "Rule",
    }]
}


def handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if url.startswith("https://www.federalregister.gov/api/v1/documents.json"):
        return httpx.Response(200, json=FEDREG)
    if url in FEEDS:
        return httpx.Response(200, text=FEEDS[url], headers={"content-type": "application/rss+xml"})
    return httpx.Response(404, text="nope")


@pytest.fixture
def transport() -> httpx.MockTransport:
    return httpx.MockTransport(handler)


SOURCES_YAML = """
sources:
  - {id: alpha, kind: rss, url: "https://alpha.test/rss", tags: [general]}
  - {id: beta, kind: rss, url: "https://beta.test/feed", tags: [general]}
  - {id: tech, kind: rss, url: "https://tech.test/rss", tags: [tech]}
  - {id: fedreg, kind: federal_register, name: Federal Register}
  - {id: broken, kind: rss, url: "https://missing.test/rss", tags: [general]}
"""

PROFILE_YAML = """
sectors:
  - {name: Technology, keywords: [AI, software], tags: [tech]}
  - {name: Health, keywords: [FDA, "medical device"]}
editions:
  morning: {title: Test Gazette, window_hours: 24, top: 3, per_sector: 2}
sinks:
  - {kind: dir, path: "%s", formats: [html, md]}
"""


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "user"
    h.mkdir()
    (h / "sources.yaml").write_text(SOURCES_YAML)
    (h / "profile.yaml").write_text(PROFILE_YAML % (tmp_path / "out"))
    return h


class FakeModel:
    name = "fake-model"

    def __init__(self, reply: dict | str):
        self.reply = reply if isinstance(reply, str) else json.dumps(reply)
        self.prompts: list[str] = []

    def complete(self, system: str, user: str) -> str:
        self.prompts.append(user)
        return self.reply
