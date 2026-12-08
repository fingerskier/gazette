"""`gazette serve`: a small local settings page on top of the config files.

The page reads and writes sources.yaml and profile.yaml through settings.Editor, so the
files remain the source of truth and can still be edited by hand. It binds to localhost,
rejects foreign Host headers (DNS rebinding), and requires a custom header on every write
so another site cannot post to it from a browser.
"""

from __future__ import annotations

import html
import re
import time
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

import feedparser
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import config as cfg, history
from . import paths, pipeline, sources
from .llm import LLMError, from_config
from .settings import Editor
from .store import Store

WRITE_HEADER = "x-gazette"
SPARK_DAYS = 14


class _RequireHeader:
    """Reject state-changing requests that lack the X-Gazette header (blocks cross-site forms)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            headers = dict(scope.get("headers") or [])
            if headers.get(WRITE_HEADER.encode()) != b"1":
                await JSONResponse({"error": "missing X-Gazette header"}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def output_dirs(config: cfg.Config) -> list[Path]:
    dirs = [Path(s.path).expanduser() for s in config.profile.sinks if s.kind == "dir"]
    return dirs or [config.home / "editions"]


def recent_editions(config: cfg.Config, limit: int = 12) -> list[dict]:
    files = [f for d in output_dirs(config) if d.is_dir() for f in d.glob("*.html")]
    files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    out = []
    for f in files[:limit]:
        m = re.match(r"(\d{4}-\d{2}-\d{2})-(\d{4})-(.+)\.html$", f.name)
        rest = m.group(3) if m else f.stem
        kind, _, words = rest.partition("-")
        with f.open(encoding="utf-8", errors="replace") as fh:
            head = fh.read(4096)
        title = re.search(r"<title>(.*?)</title>", head, re.S)
        # Edition pages are titled "<paper> — <headline>"; show the headline.
        headline = html.unescape(title.group(1)).split(" — ", 1)[-1].strip() if title else ""
        out.append({
            "file": f.name,
            "when": f"{m.group(1)} {m.group(2)[:2]}:{m.group(2)[2:]}" if m else "",
            "edition": kind,
            "title": headline or words.replace("-", " ").strip().capitalize(),
        })
    return out


def state(home: Path, now: datetime | None = None) -> dict:
    """Everything the page draws: config plus health and volume from the store."""
    now = now or datetime.now(UTC)
    config = cfg.load(home)
    db_path = paths.state_dir(home) / "gazette.db"
    store = Store(db_path)
    try:
        health = store.health()
        volume = store.daily_counts(SPARK_DAYS, now)
        recent = store.recent(SPARK_DAYS * 24, now)
        judged = store.judgments([i.id for i in recent])
    finally:
        store.close()

    start = (now - timedelta(days=SPARK_DAYS - 1)).date()
    week = now - timedelta(days=7)
    tags_by_source = {s.id: set(s.tags) for s in config.sources}
    hay = {i.id: f"{i.title} {i.summary[:600]}".lower() for i in recent}
    sectors = []
    for sector in config.profile.sectors:
        daily = [0] * SPARK_DAYS
        keyword_hits = dict.fromkeys(sector.keywords, 0)
        by_lower = {kw.lower(): kw for kw in sector.keywords}
        # One alternation per beat, longest phrases first, instead of one search per keyword.
        alternation = "|".join(re.escape(k) for k in sorted(by_lower, key=len, reverse=True))
        pattern = re.compile(rf"\b(?:{alternation})\b") if by_lower else None
        sector_tags = set(sector.tags)
        for item in recent:
            when = item.published or now
            hits = {by_lower[m] for m in pattern.findall(hay[item.id])} if pattern else set()
            if when >= week:
                for kw in hits:
                    keyword_hits[kw] += 1
            beat = judged.get(item.id, {}).get("beat:" + sector.name)
            if beat is not None:  # the classifier decides placement when it has judged the item
                matched = float(beat[1].get("noul", 0)) >= 0.5
            else:
                matched = bool(hits) or bool(tags_by_source.get(item.source_id, set()) & sector_tags)
            if matched:
                idx = (when.astimezone(UTC).date() - start).days
                if 0 <= idx < SPARK_DAYS:
                    daily[idx] += 1
        sectors.append({"name": sector.name, "tags": sector.tags, "keywords": sector.keywords,
                        "description": sector.description, "keyword_hits": keyword_hits, "daily": daily})

    def source_view(s: cfg.Source) -> dict:
        return {
            "id": s.id, "kind": s.kind, "name": s.name or s.id, "url": s.url,
            "domain": urlsplit(s.url).netloc.removeprefix("www.") if s.url else s.kind.replace("_", " "),
            "tags": s.tags, "item_kind": s.item_kind, "secret": s.secret, "private": s.private,
            "enabled": s.enabled, "params": s.params, "classify": s.classify, "lean": s.lean,
            "health": health.get(s.id), "daily": volume.get(s.id, [0] * SPARK_DAYS),
        }

    p = config.profile
    return {
        "home": str(home),
        "now": now.isoformat(),
        "days": [(start + timedelta(days=i)).isoformat() for i in range(SPARK_DAYS)],
        "sources": [source_view(s) for s in config.sources],
        "sectors": sectors,
        "leans": list(cfg.LEANS),
        "editions": [{"name": e.name, "title": e.title, "window_hours": e.window_hours, "top": e.top,
                      "per_sector": e.per_sector, "style": e.style} for e in p.editions.values()],
        "styles": list(cfg.STYLES),
        "search_kinds": list(cfg.SEARCH_KINDS),
        "archive": {"path": p.archive.path, "index": p.archive.index} if p.archive else None,
        "llm": ({"backend": p.llm.backend, "provider": p.llm.provider, "model": p.llm.model,
                 "base_url": p.llm.base_url, "api_key": p.llm.api_key} if p.llm else None),
        "outputs": [str(d) for d in output_dirs(config)],
        "recent": recent_editions(config),
        "item_kinds": list(cfg.ITEM_KINDS),
        "source_kinds": list(cfg.SOURCE_KINDS),
        "history": history.changes(home, 5),
    }


def suggest_id(url: str, taken: set[str]) -> str:
    host = urlsplit(url).netloc.lower().removeprefix("www.").removeprefix("feeds.")
    base = re.sub(r"[^a-z0-9]+", "-", host.rsplit(".", 1)[0]).strip("-")[:40] or "source"
    sid, n = base, 2
    while sid in taken:
        sid, n = f"{base}-{n}", n + 1
    return sid


def create_app(home: Path, *, client=None, model_factory=from_config, allowed_hosts=None) -> Starlette:
    http = client or sources.make_client(state_dir=paths.state_dir(home))

    async def body(request: Request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise cfg.ConfigError("expected a JSON object")
        return data

    def edit(fn) -> dict:
        ed = Editor(home)
        fn(ed)
        ed.save()
        return state(home)

    async def page(request: Request) -> Response:
        html = (resources.files("gazette") / "templates" / "settings.html").read_text(encoding="utf-8")
        return HTMLResponse(html)

    async def get_state(request: Request) -> Response:
        return JSONResponse(await run_in_threadpool(state, home))

    async def discover(request: Request) -> Response:
        data = await body(request)
        url = str(data.get("url", "")).strip()
        if not url:
            return _error("paste a site or feed URL")
        if not urlsplit(url).scheme:
            url = "https://" + url

        def run() -> dict:
            if "{secret}" in url:  # private feed: can't preview without the credential
                return {"feed_url": url, "title": "", "count": None, "latest": [],
                        "suggested_id": suggest_id(url, {s.id for s in cfg.load_sources(home)})}
            feed_url = sources.discover_feed(url, http)
            parsed = feedparser.parse(http.get(feed_url).content)
            if not parsed.entries:
                raise sources.DiscoveryError(f"{feed_url} has no entries")
            return {
                "feed_url": feed_url,
                "title": parsed.feed.get("title", ""),
                "count": len(parsed.entries),
                "latest": [e.get("title", "") for e in parsed.entries[:4]],
                "suggested_id": suggest_id(feed_url, {s.id for s in cfg.load_sources(home)}),
            }

        try:
            return JSONResponse(await run_in_threadpool(run))
        except Exception as exc:  # noqa: BLE001 - shown to the user as-is
            return _error(f"{type(exc).__name__}: {exc}", 422)

    async def add_source(request: Request) -> Response:
        data = await body(request)
        row = {k: data.get(k) for k in ("id", "kind", "name", "url", "tags", "item_kind", "secret",
                                         "private", "params", "lean")}
        row["kind"] = row["kind"] or "rss"
        row["item_kind"] = row["item_kind"] or "news"
        if data.get("headers"):
            row["headers"] = data["headers"]
        return JSONResponse(await run_in_threadpool(edit, lambda ed: ed.add_source(row)))

    async def update_source(request: Request) -> Response:
        data = await body(request)
        sid = request.path_params["sid"]
        return JSONResponse(await run_in_threadpool(edit, lambda ed: ed.update_source(sid, data)))

    async def remove_source(request: Request) -> Response:
        sid = request.path_params["sid"]
        return JSONResponse(await run_in_threadpool(edit, lambda ed: ed.remove_source(sid)))

    async def put_sectors(request: Request) -> Response:
        data = await body(request)
        return JSONResponse(await run_in_threadpool(edit, lambda ed: ed.set_sectors(data.get("sectors") or [])))

    async def put_edition(request: Request) -> Response:
        data = await body(request)
        name = request.path_params["name"]
        spec = {}
        for key in ("window_hours", "top", "per_sector"):
            if key in data:
                spec[key] = int(data[key])
        if "title" in data:
            spec["title"] = str(data["title"]).strip() or "The Gazette"
        if "style" in data:
            spec["style"] = str(data["style"])  # validated by the profile parser on save
        return JSONResponse(await run_in_threadpool(edit, lambda ed: ed.set_edition(name, spec)))

    async def delete_edition(request: Request) -> Response:
        name = request.path_params["name"]
        return JSONResponse(await run_in_threadpool(edit, lambda ed: ed.remove_edition(name)))

    async def put_archive(request: Request) -> Response:
        data = await body(request)
        path = str(data.get("path") or "").strip() or None
        return JSONResponse(await run_in_threadpool(edit, lambda ed: ed.set_archive(path)))

    async def put_llm(request: Request) -> Response:
        data = await body(request)
        llm = data.get("llm")
        return JSONResponse(await run_in_threadpool(edit, lambda ed: ed.set_llm(llm)))

    async def test_llm(request: Request) -> Response:
        def run() -> dict:
            config = cfg.load(home)
            notes: list[str] = []
            model = model_factory(config.profile.llm, notes)
            if model is None:
                return {"ok": False, "message": notes[0] if notes else "no model configured"}
            started = time.monotonic()
            try:
                reply = model.complete("Reply with one short sentence.", "Say hello to the editor.")
            except LLMError as exc:
                return {"ok": False, "message": str(exc)}
            return {"ok": True, "message": reply.strip()[:200], "model": model.name,
                    "seconds": round(time.monotonic() - started, 1)}

        return JSONResponse(await run_in_threadpool(run))

    async def fetch_now(request: Request) -> Response:
        def run() -> dict:
            report = pipeline.fetch(cfg.load(home), client=http)
            return {"fetched": report.fetched, "new": report.new, "errors": report.errors, "state": state(home)}

        return JSONResponse(await run_in_threadpool(run))

    async def print_edition(request: Request) -> Response:
        name = request.path_params["name"]

        def run() -> dict:
            edition, written, _ = pipeline.brief(cfg.load(home), name, client=http)
            html = next((p for p in written if p.suffix == ".html"), None)
            return {"headline": edition.headline, "file": html.name if html else None,
                    "notes": edition.notes, "state": state(home)}

        return JSONResponse(await run_in_threadpool(run))

    async def read(request: Request) -> Response:
        name = request.path_params["file"]
        if "/" in name or not name.endswith((".html", ".md")):
            return _error("not found", 404)
        for d in output_dirs(cfg.load(home)):
            f = d / name
            if f.is_file():
                return FileResponse(f)
        return _error("not found", 404)

    routes = [
        Route("/", page),
        Route("/api/state", get_state),
        Route("/api/discover", discover, methods=["POST"]),
        Route("/api/sources", add_source, methods=["POST"]),
        Route("/api/sources/{sid}", update_source, methods=["PATCH"]),
        Route("/api/sources/{sid}", remove_source, methods=["DELETE"]),
        Route("/api/sectors", put_sectors, methods=["PUT"]),
        Route("/api/editions/{name}", put_edition, methods=["PUT"]),
        Route("/api/editions/{name}", delete_edition, methods=["DELETE"]),
        Route("/api/archive", put_archive, methods=["PUT"]),
        Route("/api/llm", put_llm, methods=["PUT"]),
        Route("/api/llm/test", test_llm, methods=["POST"]),
        Route("/api/fetch", fetch_now, methods=["POST"]),
        Route("/api/print/{name}", print_edition, methods=["POST"]),
        Route("/read/{file}", read),
    ]

    async def config_error(request: Request, exc: Exception) -> Response:
        return _error(str(exc), 404 if isinstance(exc, KeyError) else 400)

    app = Starlette(
        routes=routes,
        middleware=[
            Middleware(TrustedHostMiddleware,
                       allowed_hosts=allowed_hosts or ["127.0.0.1", "localhost", "[::1]"]),
            Middleware(_RequireHeader),
        ],
        exception_handlers={cfg.ConfigError: config_error, KeyError: config_error},
    )
    return app


def serve(home: Path, host: str = "127.0.0.1", port: int = 8742) -> None:
    import uvicorn

    hosts = ["127.0.0.1", "localhost", "[::1]"] + ([host] if host not in ("127.0.0.1", "0.0.0.0") else [])
    uvicorn.run(create_app(home, allowed_hosts=hosts), host=host, port=port, log_level="warning")
