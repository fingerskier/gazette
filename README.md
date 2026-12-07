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

Status: early. Briefs, ask mode and the settings desk work end to end; scheduling and the
agent (MCP) interface come next.

## Quick start

```sh
uv sync
uv run gazette init                 # creates ~/.config/gazette from examples
uv run gazette brief --no-llm --open
uv run gazette serve --open          # the settings desk at http://localhost:8742/
```

Set `llm:` in `profile.yaml` to have a model write the copy instead of quoting summaries:
any OpenAI-compatible endpoint (Ollama, vLLM, a hosted API), or, with `backend: hermes`, a
provider you are already signed in to in [Hermes Agent](https://github.com/NousResearch/hermes-agent)
(`anthropic`, `openai-codex`, `xai-oauth`, ...). Hermes supplies the credential; gazette never
sees it.

## The settings desk

`gazette serve` opens a small local page over the same config files:

- **The wires**: every source as a card under the beat it feeds, with a health dot from its
  last fetches and a 14-day volume sparkline. Toggle sources on and off, retag them, or paste
  any site URL to add one (gazette finds the feed and previews it first). Private sources take
  a secret *reference* such as `env:MY_TOKEN`; the page refuses raw secrets.
- **Your beats**: each sector's coverage over 14 days, and its keywords as chips sized by how
  many stories they caught this week, so dead keywords stand out. Add, drop, reorder.
- **Press schedule**: each edition's look-back window drawn on a timeline, with steppers for
  story counts and a Print button.
- **Back office**: where ask-mode research is filed, and which model writes (with a test).

The YAML files stay the source of truth. Edits keep your comments and layout, are validated
with the engine's own parser before saving, and files whose data did not change are left
alone. The page listens on localhost only, rejects foreign `Host` headers, and requires a
custom header on every write.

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
gazette serve [--port 8742] [--open]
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
  llm.py        writer models: OpenAI-compatible client, Hermes bridge
  render.py     HTML and Markdown (with frontmatter) renderers and sinks
  pipeline.py   fetch → store → collate → write → render → deliver
  settings.py   comment-preserving, validated edits to the config files
  web.py        the settings desk (`gazette serve`)
  cli.py
```

## Development

```sh
uv run pytest
```

Tests run offline with fixture feeds and a fake model.
