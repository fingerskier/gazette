"""gazette command line."""

from __future__ import annotations

import argparse
import re
import sys
import webbrowser
from importlib import resources
from urllib.parse import urlsplit

from . import config as cfg
from . import paths, pipeline, sources

def cmd_init(args) -> int:
    home = paths.user_dir(args.home)
    home.mkdir(parents=True, exist_ok=True)
    for name in ("sources.yaml", "profile.yaml"):
        target = home / name
        if target.exists() and not args.force:
            print(f"kept existing {target}")
            continue
        src = resources.files("gazette") / "examples" / name
        target.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"wrote {target}")
    gitignore = home / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("state/\neditions/\n.env\n", encoding="utf-8")
    print(f"user directory: {home}")
    return 0


def cmd_path(args) -> int:
    print(paths.user_dir(args.home))
    return 0


def cmd_sources(args) -> int:
    home = paths.user_dir(args.home)
    srcs = cfg.load_sources(home)
    if args.action == "list":
        for s in srcs:
            flags = ",".join(f for f in ("private" if s.private else "", "" if s.enabled else "disabled") if f)
            print(f"{s.id:24} {s.kind:17} {','.join(s.tags):16} {s.url or s.params} {flags}")
        return 0
    if args.action == "add":
        url = args.url
        kind = args.kind
        if kind == "rss" and not args.no_discover:
            url = discover_feed(url)
        sid = args.id or re.sub(r"[^a-z0-9]+", "-", urlsplit(url).netloc.lower().removeprefix("www.")).strip("-")
        if any(s.id == sid for s in srcs):
            print(f"source id {sid!r} already exists", file=sys.stderr)
            return 1
        new = cfg.parse_source({
            "id": sid, "kind": kind, "url": url, "name": args.name or "",
            "tags": args.tag or [], "item_kind": args.item_kind,
            "secret": args.secret, "private": args.private,
        })
        if new.kind == "rss":  # prove it works before saving
            items = sources.ADAPTERS[new.kind](new, sources.make_client(state_dir=paths.state_dir(paths.user_dir(args.home))))
            print(f"fetched {len(items)} items from {url}")
        cfg.save_sources(home, srcs + [new])
        print(f"added {sid}")
        return 0
    if args.action in ("remove", "enable", "disable"):
        match = [s for s in srcs if s.id == args.url]
        if not match:
            print(f"no source {args.url!r}", file=sys.stderr)
            return 1
        if args.action == "remove":
            srcs = [s for s in srcs if s.id != args.url]
        else:
            match[0].enabled = args.action == "enable"
        cfg.save_sources(home, srcs)
        print(f"{args.action}d {args.url}")
        return 0
    return 2


def discover_feed(url: str) -> str:
    try:
        return sources.discover_feed(url, sources.make_client(state_dir=paths.state_dir(paths.user_dir(args.home))))
    except sources.DiscoveryError as exc:
        raise SystemExit(str(exc)) from exc


def cmd_fetch(args) -> int:
    config = cfg.load(paths.user_dir(args.home))
    report = pipeline.fetch(config)
    print(f"fetched {report.fetched} items, {report.new} new")
    for sid, err in report.errors.items():
        print(f"  ! {sid}: {err}", file=sys.stderr)
    return 0


def cmd_brief(args) -> int:
    config = cfg.load(paths.user_dir(args.home))
    edition, written, report = pipeline.brief(
        config, args.edition, use_llm=not args.no_llm, skip_fetch=args.no_fetch, style=args.style
    )
    if report:
        print(f"fetched {report.fetched} items, {report.new} new")
        for sid, err in report.errors.items():
            print(f"  ! {sid}: {err}", file=sys.stderr)
    print(f"{edition.headline}  [{edition.writer}, {len(edition.citations)} citations]")
    for note in edition.notes:
        print(f"  note: {note}")
    for p in written:
        print(p)
    if args.open:
        html = next((p for p in written if p.suffix == ".html"), None)
        if html:
            webbrowser.open(html.as_uri())
    return 0


def cmd_ask(args) -> int:
    from .ask import ask

    config = cfg.load(paths.user_dir(args.home))
    question = " ".join(args.question)
    result = ask(config, question, use_llm=not args.no_llm, save=not args.no_save,
                 followups=not args.no_followups)
    e = result.edition
    print(f"searched: {' | '.join(result.queries)}")
    for name, err in result.errors.items():
        print(f"  ! {name}: {err}", file=sys.stderr)
    print(f"{e.headline}  [{e.writer}, {len(e.citations)} citations, {len(result.items)} items]")
    for note in e.notes:
        print(f"  note: {note}")
    for p in result.written:
        print(p)
    if result.archived:
        print(f"archived: {result.archived}")
    if args.open:
        html = next((p for p in result.written if p.suffix == ".html"), None)
        if html:
            webbrowser.open(html.as_uri())
    return 0


def cmd_serve(args) -> int:
    from . import web

    home = paths.user_dir(args.home)
    cfg.load(home)  # fail fast on a broken config
    url = f"http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}/"
    print(f"gazette desk: {url}  (Ctrl-C to stop)")
    if args.open:
        webbrowser.open(url)
    web.serve(home, host=args.host, port=args.port)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gazette", description="Collate sources into a cited newspaper.")
    ap.add_argument("--home", help="user directory (default $GAZETTE_HOME or ~/.config/gazette)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create a user directory from examples")
    p.add_argument("--force", action="store_true", help="overwrite existing config files")
    p.set_defaults(fn=cmd_init)

    sub.add_parser("path", help="print the user directory").set_defaults(fn=cmd_path)

    p = sub.add_parser("sources", help="list, add, remove, enable or disable sources")
    p.add_argument("action", choices=["list", "add", "remove", "enable", "disable"])
    p.add_argument("url", nargs="?", help="URL to add, or source id to change")
    p.add_argument("--id")
    p.add_argument("--name")
    p.add_argument("--kind", default="rss", choices=cfg.SOURCE_KINDS)
    p.add_argument("--tag", action="append", help="repeatable; 'general' feeds Top Stories")
    p.add_argument("--item-kind", default="news", choices=cfg.ITEM_KINDS)
    p.add_argument("--secret", help="credential reference, e.g. env:MY_TOKEN")
    p.add_argument("--private", action="store_true")
    p.add_argument("--no-discover", action="store_true", help="do not look for a feed link on HTML pages")
    p.set_defaults(fn=cmd_sources)

    sub.add_parser("fetch", help="fetch all sources into the store").set_defaults(fn=cmd_fetch)

    p = sub.add_parser("brief", help="fetch, collate, write and deliver an edition")
    p.add_argument("edition", nargs="?", help="edition name from profile.yaml (default: first)")
    p.add_argument("--no-llm", action="store_true", help="extractive copy only")
    p.add_argument("--no-fetch", action="store_true", help="use what is already in the store")
    p.add_argument("--style", choices=cfg.STYLES, help="override the edition's style: one-page synopsis or full paper")
    p.add_argument("--open", action="store_true", help="open the HTML in a browser")
    p.set_defaults(fn=cmd_brief)

    p = sub.add_parser("ask", help="research a topic and write a cited report")
    p.add_argument("question", nargs="+")
    p.add_argument("--no-llm", action="store_true", help="extractive copy, no follow-up searches")
    p.add_argument("--no-followups", action="store_true", help="search the question only")
    p.add_argument("--no-save", action="store_true", help="do not save the raw aggregate to the archive")
    p.add_argument("--open", action="store_true", help="open the HTML in a browser")
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("serve", help="open the settings desk in a browser")
    p.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1, local only)")
    p.add_argument("--port", type=int, default=8742)
    p.add_argument("--open", action="store_true", help="open it in a browser")
    p.set_defaults(fn=cmd_serve)

    args = ap.parse_args(argv)
    if args.cmd == "sources" and args.action != "list" and not args.url:
        ap.error(f"sources {args.action} needs a URL or source id")
    try:
        return args.fn(args)
    except (cfg.ConfigError, paths.UserDirError, KeyError) as exc:
        print(f"gazette: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
