# gazette

A personal newspaper engine. Gazette reads any sources you point it at (news outlets,
government records, community sites, and private feeds only you can access), groups what
they say into stories, and writes a brief: by default a one-page TLDR (a short synopsis of
the whole feed, then one cited line per story linking straight to the articles), or a full
newsprint edition with written stories and numbered citations.

- **Top Stories**: what's trending, ranked by how many independent publishers carry it.
- **Your sectors**: important news in the areas you track, from keywords and source tags.
- **Ask about anything**: `gazette ask "a person, event or topic"` searches news, government
  records, supporting data and research (open-data catalogs, think tanks, pollsters,
  scholarship), background and discussion, follows up on gaps, extracts article text, and
  writes a cited report. The raw material it gathered can be saved to an archive folder (for
  example a knowledge base) as Markdown.
- **Sourcing you can see**: every story is graded (primary record, corroborated, single
  source, community report, reference). The writer can say anything, but copy that isn't backed by a
  fetched item is marked unverified, disputed, opinion or uncited. Citations that don't
  point to a fetched item are removed, and the copy is marked "citation removed".

Status: early. Briefs, ask mode, the settings desk and scheduled briefs work end to end; the
agent (MCP) interface comes next.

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

## Briefs: synopsis or full paper

Each edition in `profile.yaml` has a `style`:

- `synopsis` (default): one printed page. A headline and a 3-4 sentence synopsis of the
  whole feed, then every story as one cited sentence with links to the articles themselves
  (publisher names), plus small markers for coverage balance, topic and partisan issues.
- `full`: the newspaper, with written stories, paragraphs and a numbered source list.

Switch per edition on the settings page, or for one run with `gazette brief --style full`.

## Research and data

News is what briefs print. Sources whose `item_kind` is `research`, `data` or `reference`
(think tanks, pollsters, statistical agencies, fact-checkers, encyclopedias) are kept out of
briefs and used by `gazette ask`, which lays them out as Data, Research and Background
sections beside the coverage. The writer uses data for figures, attributes research to its
issuer (naming its lean when you set one), and says what each item can and cannot show.

They come in two ways:

- **Feeds**, polled like any source and found later by searching the store:
  `{id: heritage, kind: rss, url: "https://www.heritage.org/rss", item_kind: research, lean: right}`
- **Searchable sources**, queried live when you ask, never polled (no keys needed):
  - `kind: wordpress, url: https://site` uses the site search of WordPress sites (many think tanks and
    pollsters).
  - `kind: socrata, url: https://data.texas.gov` searches an open-data catalog's datasets.
  - `kind: openalex` searches scholarly works (newest ten years by default;
    `params: {open_access: true}` keeps only works anyone can read and links the readable copy).
  - `kind: doaj` searches open-access journals (Directory of Open Access Journals).
  - `kind: arxiv` searches arXiv preprints.
  - Keyed public-records and data APIs (each needs `secret: env:NAME`; add `private: false`,
    since the records are public and only the key is yours):
    `govinfo` (bills, Congressional Record, hearings, reports; api.data.gov key),
    `regulations` (regulations.gov rulemaking; api.data.gov key), `openstates` (state bills,
    `params: {jurisdiction: tx}`), `legiscan` (bills; `params: {state: US}` for Congress),
    `fred` (economic series with their latest value), `courtlistener` (court opinions) and
    `guardian` (Guardian archive). Full-text APIs keep only results whose title names the topic.

Site searches and catalogs match every word, so when a whole question finds nothing,
gazette searches its main keywords separately and ranks results by how many they match.

## Credentials

Config names a secret (`secret: env:NAME`); it never contains one. NAME is read from the
environment or, failing that, from `<user dir>/secrets.env` (`NAME=value` lines, mode 600).
The file exists because schedulers may scrub secrets from the jobs they run (Hermes cron
does). Errors from keyed requests have the key redacted before they are reported.

## Scheduling

`integrations/hermes/gazette-brief.sh EDITION` writes a brief, opens it in the browser, and
prints a one-line notice and the file path. Any scheduler can run it. With
[Hermes Agent](https://github.com/NousResearch/hermes-agent) cron, put a two-line wrapper per
edition in `~/.hermes/scripts/` (for example `exec /path/to/gazette/integrations/hermes/gazette-brief.sh morning`)
and create a script-only job:

```
hermes cron create "0 7 * * *" --script gazette-morning.sh --no-agent --catch-up on \
  --timezone America/Chicago --name "Gazette morning brief"
```

The script launches the browser as its own unit (`uwsm app` or `systemd-run --user`) so it
does not die with the scheduler. Set `GAZETTE_NO_OPEN=1` to skip opening.

## Being a good citizen

Gazette reads other people's sites, so it paces itself (`src/gazette/polite.py`):

- One request at a time per host, at least a second apart (three for arXiv).
- A host that answers 429 or 503 is left alone for as long as its Retry-After says, or an
  hour if it doesn't say. A bot challenge, or a 403 on an API or feed, earns 12 hours.
  Cooling hosts are skipped and reported, and the cooldowns
  (`<user dir>/state/cooldowns.json`) carry over to the next run. A paywall 403 on one
  article does not count.
- Feeds are fetched with conditional GET, so an unchanged feed costs the site a 304.
- Article text is only fetched where robots.txt allows it.

## Balance

Sources can carry an optional `lean` (left, lean-left, center, lean-right, right): the outlet's
usual position as media-bias raters describe it, set by you and editable on the settings
page. It never labels an article. With leans set, each story shows which camps carried it, as
five squares running left to right; a story that at least three rated outlets covered, all on
one side, is flagged "covered only on the left/right". The settings page shows a balance bar
for each group of sources. Read the squares alongside the classifier's article-level signals:
a right-leaning outlet can run straight news, and the reverse.

## Classification

With a `classify:` block in `profile.yaml` and a [TypeSafe](https://typesafe.ai) key in the
environment (`TYPESAFE_API_KEY` by default), each item is judged by Jev, a model that
answers typed questions with calibrated probabilities:

| Judgment | Question type | Read from | Used for |
| --- | --- | --- | --- |
| Topic | choice of 10 | headline + summary | topic chip, at-a-glance mix |
| Good or bad news | 5-level score | headline + summary | good/bad gauge |
| Kind of writing | choice: report, analysis, opinion, official, feature | headline + summary | badges; the writer attributes opinion and official claims |
| Partisan issue | yes/no | headline + summary | partisan marker |
| On each beat | yes/no per sector | headline + summary | which sector page a story goes to |
| Value frames | yes/no each: humanitarian, libertarian, institutionalist | article text | shown on partisan stories |

Answers below a confidence threshold are not shown. Frames are separate yes/no questions
because coverage can use several frames or none; they describe the values the coverage
appeals to, not the outlet's politics. Each item is judged once per question (answers are
stored, and a question is re-asked only when its wording changes); a typical brief costs
about two cents the first time and fractions of a cent after. Items from private sources
are never sent unless the source sets `classify: true`. Without a key, beats fall back to
keyword matching. Ask-mode archives record each item's confident judgments.

Before shipping the frames we checked them: known-frame paragraphs were classified 12/12,
answers did not change when option order was reversed, and on real partisan articles the
yes/no answers matched a reviewer's read of the six checked by hand (a small sample, not an
accuracy measurement). Libertarian framing was recognised in the test paragraphs but never
came up in the real feed. A forced "which frame dominates" pick did not hold up: it
always names a frame, even for horse-race stories with none, so gazette does not use it.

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
gazette brief [EDITION] [--style synopsis|full] [--no-llm] [--no-fetch] [--open]
gazette ask QUESTION... [--no-llm] [--no-followups] [--no-save] [--open]
gazette serve [--port 8742] [--open]
```

Ask mode uses free, keyless providers: Bing News and Google News RSS, Wikipedia, the
Federal Register, Hacker News, your searchable sources (WordPress sites, open-data catalogs,
OpenAlex), and your own store (which includes your private sources).
Google News links are resolved to publisher pages when Google allows it; when it rate
limits, the report says so and keeps the Google link. Article text is extracted from
publicly served pages only.

## Layout

```
src/gazette/
  sources.py    feed adapters: rss, federal_register; feed discovery
  polite.py     per-host pacing, cooldowns, conditional GET
  search.py     ask-mode search: news providers, searchable sources (wordpress, socrata,
                openalex), Google News link resolution
  extract.py    article text extraction (robots.txt-aware)
  ask.py        search → follow up → extract → group → write → archive
  archive.py    raw topic aggregates (Markdown) and their index
  store.py      SQLite item store, deduplicated by normalized URL
  collate.py    story clustering, Top Stories and sector ranking
  write.py      extractive or LLM writer; citation validation and qualifiers
  llm.py        writer models: OpenAI-compatible client, Hermes bridge
  judge.py      item judgments (TypeSafe Jev): topic, tone, form, partisanship, frames, beats
  render.py     HTML and Markdown (with frontmatter) renderers and sinks
  templates/    edition (full paper), synopsis (one page), shared markers, settings page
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
