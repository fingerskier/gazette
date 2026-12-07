# gazette

A personal newspaper engine. Gazette reads any sources you point it at (news outlets,
government records, community sites, and private feeds only you can access), groups what
they say into stories, and writes a newsprint-style edition: a headline, a solid opening
paragraph, then sections with numbered citations.

- **Top Stories**: what's trending, ranked by how many independent publishers carry it.
- **Your sectors**: important news in the areas you track, from keywords and source tags.
- **Ask about anything**: `gazette ask "a person, event or topic"` searches news, government
  records, background and discussion, follows up on gaps, extracts article text, and writes
  a cited report. The raw material it gathered can be saved to an archive folder (for
  example a knowledge base) as Markdown.
- **Sourcing you can see**: every story is graded (primary record, corroborated, single
  source, community report, reference). The writer can say anything, but copy that isn't backed by a
  fetched item is marked unverified, disputed, opinion or uncited. Citations that don't
  point to a fetched item are removed, and the copy is marked "citation removed".

Status: early. Briefs and ask mode work end to end; the settings page, scheduling and the
agent (MCP) interface come next.

## Quick start

```sh
uv sync
uv run gazette init                 # creates ~/.config/gazette from examples
uv run gazette brief --no-llm --open
```

Set `llm:` in `profile.yaml` to any OpenAI-compatible endpoint (for example `hermes proxy
start`, Ollama, or a hosted API) to have a model write the copy instead of quoting summaries.

## Your data stays out of this repo

This repository is public and holds only code and generic examples. Everything personal
lives in the **user directory** (`$GAZETTE_HOME`, default `~/.config/gazette`):

| File | Holds |
|---|---|
| `sources.yaml` | what to read: feeds, government APIs, private sources |
| `profile.yaml` | sectors you track, editions, output sinks, LLM endpoint |
| `state/gazette.db` | fetched items (SQLite) |
| `editions/` | rendered editions and reports, unless sinks send them elsewhere |

Topic aggregates from `gazette ask` go to the `archive:` folder you choose, if any.

- The engine refuses a user directory inside its own checkout.
- Credentials are **referenced**, never stored: `secret: env:MY_TOKEN`, with `{secret}` in a
  URL or header template. A source with a secret is private automatically, and its
  citations are labelled as private.

## Commands

```
gazette init                       create the user directory
gazette sources list
gazette sources add URL [--tag general] [--item-kind primary] [--secret env:NAME]
                                   (an HTML page URL is resolved to the feed it advertises)
gazette sources remove|enable|disable ID
gazette fetch                      fetch all sources into the store
gazette brief [EDITION] [--no-llm] [--no-fetch] [--open]
gazette ask QUESTION... [--no-llm] [--no-followups] [--no-save] [--open]
```

Ask mode uses free, keyless providers: Bing News and Google News RSS, Wikipedia, the
Federal Register, Hacker News, and your own store (which includes your private sources).
Google News links are resolved to publisher pages when Google allows it; when it rate
limits, the report says so and keeps the Google link. Article text is extracted from
publicly served pages only.

## Layout

```
src/gazette/
  sources.py    adapters: rss, federal_register (more to come)
  search.py     ask-mode search providers and Google News link resolution
  extract.py    article text extraction
  ask.py        search → follow up → extract → group → write → archive
  archive.py    raw topic aggregates (Markdown) and their index
  store.py      SQLite item store, deduplicated by normalized URL
  collate.py    story clustering, Top Stories and sector ranking
  write.py      extractive or LLM writer; citation validation and qualifiers
  llm.py        OpenAI-compatible client
  render.py     HTML and Markdown (with frontmatter) renderers and sinks
  pipeline.py   fetch → store → collate → write → render → deliver
  cli.py
```

## Development

```sh
uv run pytest
```

Tests run offline with fixture feeds and a fake model.
