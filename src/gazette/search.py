"""Search providers for ask mode. Each turns a query into Items.

The built-in providers are keyless. Searchable source kinds (SEARCHERS) may need a key,
named by the source's `secret: env:NAME` and never written in config.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import feedparser
import httpx

from . import credentials
from .config import Source
from .models import Item, item_id
from .sources import _request, struct_time, clean_text, fetch_federal_register
from .store import Store

Provider = Callable[[str, httpx.Client, int], list[Item]]


def bing_news(query: str, client: httpx.Client, limit: int) -> list[Item]:
    resp = client.get("https://www.bing.com/news/search",
                      params={"q": query, "format": "rss", "count": str(limit)})
    resp.raise_for_status()
    items = []
    for e in feedparser.parse(resp.content).entries[:limit]:
        link = e.get("link", "")
        real = parse_qs(urlsplit(link).query).get("url", [link])[0]  # unwrap apiclick redirect
        items.append(Item(
            source_id="search:bing_news", url=real, title=clean_text(e.get("title"), 300),
            summary=clean_text(e.get("summary")),
            publisher=e.get("news_source") or urlsplit(real).netloc.removeprefix("www."),
            published=struct_time(e.get("published_parsed")),
        ))
    return items


def google_news(query: str, client: httpx.Client, limit: int) -> list[Item]:
    resp = client.get("https://news.google.com/rss/search",
                      params={"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    resp.raise_for_status()
    items = []
    for e in feedparser.parse(resp.content).entries[:limit]:
        publisher = (e.get("source") or {}).get("title") or "Google News"
        title = clean_text(e.get("title"), 300)
        if title.endswith(f" - {publisher}"):
            title = title[: -len(publisher) - 3]
        items.append(Item(
            source_id="search:google_news", url=e.get("link", ""), title=title,
            summary="",  # Google News RSS carries no summary text
            publisher=publisher, published=struct_time(e.get("published_parsed")),
        ))
    return items


def wikipedia(query: str, client: httpx.Client, limit: int) -> list[Item]:
    resp = client.get("https://en.wikipedia.org/w/api.php", params={
        "action": "query", "format": "json", "generator": "search", "gsrsearch": query,
        "gsrlimit": str(min(limit, 3)), "prop": "extracts|info", "exintro": "1",
        "explaintext": "1", "inprop": "url",
    })
    resp.raise_for_status()
    pages = sorted((resp.json().get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    return [
        Item(source_id="search:wikipedia", url=p["fullurl"], title=p["title"],
             summary=clean_text(p.get("extract"), 900), publisher="Wikipedia",
             published=None, kind="reference", text=p.get("extract", ""))
        for p in pages if p.get("fullurl")
    ]


def federal_register(query: str, client: httpx.Client, limit: int) -> list[Item]:
    src = Source(id="search:federal_register", kind="federal_register", name="Federal Register",
                 params={"term": query, "per_page": min(limit, 20), "order": "relevance"})
    return fetch_federal_register(src, client)


def hacker_news(query: str, client: httpx.Client, limit: int) -> list[Item]:
    resp = client.get("https://hn.algolia.com/api/v1/search",
                      params={"query": query, "tags": "story", "hitsPerPage": str(min(limit, 10))})
    resp.raise_for_status()
    items = []
    for hit in resp.json().get("hits", []):
        discussion = f"https://news.ycombinator.com/item?id={hit['objectID']}"
        items.append(Item(
            source_id="search:hacker_news", url=discussion,
            title=clean_text(hit.get("title"), 300),
            summary=f"{hit.get('points', 0)} points, {hit.get('num_comments', 0)} comments. "
                    f"Links to {hit.get('url') or 'a text post'}.",
            publisher="Hacker News",
            published=datetime.fromtimestamp(hit["created_at_i"], UTC) if hit.get("created_at_i") else None,
            kind="community",
        ))
    return items


def _iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


WP_SKIP = ("page", "attachment", "nav_menu_item", "email", "newsletter")
_STOP = {"the", "and", "for", "with", "what", "how", "why", "who", "does", "did", "are", "was", "about",
         "from", "this", "that", "into", "over", "after", "new", "latest", "news"}


def keywords(query: str, n: int = 3) -> list[str]:
    """Up to n content words of a query, longest first."""
    words = [w for w in re.findall(r"[\w'-]+", query.lower()) if len(w) > 2 and w not in _STOP]
    return sorted(dict.fromkeys(words), key=len, reverse=True)[:n]


def _first_hits(fetch: Callable[[str], list], query: str, text: Callable[[dict], str], limit: int) -> list:
    """Hits for the whole query; failing that, for each keyword, ranked by keywords matched.

    Site searches and data catalogs match every word, so a full question often finds
    nothing. The per-word fallback runs only when the whole query came back empty.
    """
    hits = fetch(query)
    words = keywords(query)
    if hits or len(words) < 2:
        return hits or (fetch(words[0]) if words and words[0] != query.lower() else [])
    pooled: dict[str, tuple[int, int, dict]] = {}
    for word in words:
        for position, hit in enumerate(fetch(word)):
            key = json.dumps(hit, sort_keys=True, default=str)[:400]
            haystack = text(hit).lower()
            pooled.setdefault(key, (sum(w in haystack for w in words), position, hit))
    # Most keywords matched first; among equals, interleave each keyword's best hits.
    ranked = sorted(pooled.values(), key=lambda t: (-t[0], t[1]))
    return [hit for *_, hit in ranked][:limit]


def search_wordpress(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """Site search on a WordPress site (most think tanks, pollsters and many publishers)."""
    def fetch(q: str) -> list:
        resp = _request(src, client, src.url.rstrip("/") + "/wp-json/wp/v2/search",
                        params={"search": q, "per_page": str(min(limit, 10)), "_embed": "self"})
        return resp.json()

    def text(hit: dict) -> str:
        post = ((hit.get("_embedded") or {}).get("self") or [{}])[0]
        return f"{hit.get('title', '')} {(post.get('excerpt') or {}).get('rendered', '')}"

    items = []
    for hit in _first_hits(fetch, query, text, min(limit, 10)):
        if any(skip in str(hit.get("subtype", "")) for skip in WP_SKIP) or not hit.get("url"):
            continue
        post = ((hit.get("_embedded") or {}).get("self") or [{}])[0]
        items.append(Item(
            source_id=src.id, url=hit["url"], title=clean_text(hit.get("title"), 300),
            summary=clean_text((post.get("excerpt") or {}).get("rendered")),
            publisher=src.name or urlsplit(src.url).netloc.removeprefix("www."),
            published=_iso(post.get("date_gmt") or post.get("date")), kind=src.item_kind,
        ))
    return items


def search_socrata(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """Dataset search in a Socrata open-data portal (e.g. data.texas.gov)."""
    domain = urlsplit(src.url).netloc or src.url

    def fetch(q: str) -> list:
        resp = _request(src, client, "https://api.us.socrata.com/api/catalog/v1",
                        params={"domains": domain, "q": q, "limit": str(min(limit, 10))})
        return resp.json().get("results", [])

    def text(hit: dict) -> str:
        res = hit.get("resource") or {}
        return f"{res.get('name', '')} {res.get('description', '')}"

    items = []
    for hit in _first_hits(fetch, query, text, min(limit, 10)):
        res = hit.get("resource") or {}
        columns = ", ".join((res.get("columns_name") or [])[:12])
        summary = clean_text(res.get("description"), 500)
        if columns:
            summary += f" Columns: {columns}."
        items.append(Item(
            source_id=src.id, url=hit.get("permalink") or hit.get("link", ""), title=clean_text(res.get("name"), 300),
            summary=summary.strip(), publisher=src.name or domain,
            published=_iso(res.get("data_updated_at") or res.get("updatedAt")), kind=src.item_kind,
        ))
    return [i for i in items if i.url]


def _abstract(index: dict | None) -> str:
    if not index:
        return ""
    words = sorted((pos, word) for word, positions in index.items() for pos in positions)
    return " ".join(w for _, w in words)


def search_openalex(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """Scholarly works from OpenAlex, newest decade by default (params.filter overrides)."""
    since = datetime.now(UTC).year - int(src.params.get("years", 10))
    flt = src.params.get("filter", f"from_publication_date:{since}-01-01")
    if src.params.get("open_access"):
        flt += ",is_oa:true"  # only works anyone can read
    params = {"search": query, "per_page": str(min(limit, 10)), "filter": flt,
              "select": "id,title,publication_date,doi,primary_location,best_oa_location,cited_by_count,"
                        "abstract_inverted_index"}
    if src.params.get("mailto"):
        params["mailto"] = src.params["mailto"]
    if src.secret:
        params["api_key"] = credentials.resolve(src.secret)
    resp = _request(src, client, src.url or "https://api.openalex.org/works", params=params)
    resp.raise_for_status()
    items = []
    for work in resp.json().get("results", []):
        loc = work.get("primary_location") or {}
        venue = (loc.get("source") or {}).get("display_name") or "OpenAlex"
        oa = work.get("best_oa_location") or {}
        # Link the readable open-access copy when there is one, else the DOI.
        url = (oa.get("landing_page_url") or oa.get("pdf_url") if src.params.get("open_access") else None) \
            or work.get("doi") or loc.get("landing_page_url") or work.get("id", "")
        abstract = clean_text(_abstract(work.get("abstract_inverted_index")), 700)
        items.append(Item(
            source_id=src.id, url=url, title=clean_text(work.get("title"), 300),
            summary=f"{abstract} ({work.get('cited_by_count', 0)} citations)".strip(),
            publisher=venue, published=_iso(work.get("publication_date")), kind=src.item_kind,
        ))
    return [i for i in items if i.url and i.title]


def search_doaj(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """Articles in open-access journals listed by the Directory of Open Access Journals."""
    safe = re.sub(r'[\\/:"()\[\]{}^~*?!+&|-]+', " ", query).strip()
    resp = _request(src, client, "https://doaj.org/api/search/articles/" + quote(safe),
                    params={"pageSize": str(min(limit, 10))})
    items = []
    for hit in resp.json().get("results", []):
        bib = hit.get("bibjson") or {}
        links = bib.get("link") or []
        url = next((l.get("url") for l in links if l.get("type") == "fulltext"), None) or \
            next((l.get("url") for l in links), None)
        if not url or not bib.get("title"):
            continue
        year = bib.get("year")
        items.append(Item(
            source_id=src.id, url=url, title=clean_text(bib["title"], 300),
            summary=clean_text(bib.get("abstract"), 700),
            publisher=(bib.get("journal") or {}).get("title") or "DOAJ",
            published=_iso(f"{year}-01-01") if year and str(year).isdigit() else None, kind=src.item_kind,
        ))
    return items


def search_arxiv(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """Preprints from arXiv: every keyword first, any keyword if that finds nothing."""
    words = keywords(query, 4) or [query]
    items: list[Item] = []
    for joiner in (" AND ", " OR "):
        resp = _request(src, client, "https://export.arxiv.org/api/query", params={
            "search_query": joiner.join(f"all:{w}" for w in words), "max_results": str(min(limit, 10)),
            "sortBy": "relevance"})
        for e in feedparser.parse(resp.content).entries:
            cat = (e.get("arxiv_primary_category") or {}).get("term", "")
            items.append(Item(
                source_id=src.id, url=e.get("link", ""), title=clean_text(e.get("title"), 300),
                summary=clean_text(e.get("summary"), 700),
                publisher=f"arXiv {cat}".strip(), published=struct_time(e.get("published_parsed")),
                kind=src.item_kind,
            ))
        if items or len(words) < 2:
            break
    return [i for i in items if i.url]

def titled(items: list[Item], query: str, ignore: tuple[str, ...] = ()) -> list[Item]:
    """Items whose title names at least one of the query's content words (by stem).

    Full-text APIs (regulations.gov, legislature and newspaper searches) match a word anywhere
    in a long document, so most of their hits are off topic; a title mention is a cheap test.
    """
    skip = {w.lower() for w in ignore}
    stems = [w[:max(4, len(w) - 2)] for w in re.findall(r"[\w'-]+", query.lower())
             if len(w) > 2 and w not in _STOP and w not in skip]
    if not stems:
        return items
    scored = [(sum(st in i.title.lower() for st in stems), n, i) for n, i in enumerate(items)]
    need = 2 if len(stems) >= 3 and any(sc >= 2 for sc, _, _ in scored) else 1
    return [i for sc, _, i in sorted(scored, key=lambda t: (-t[0], t[1])) if sc >= need]


def _key(src: Source) -> str:
    key = credentials.resolve(src.secret)
    if not key:
        raise credentials.SecretError(f"source {src.id} needs a key: set secret: env:NAME")
    return key


def _since(src: Source, years: int) -> int:
    return datetime.now(UTC).year - int(src.params.get("years", years))


GOVINFO_COLLECTIONS = {
    "CREC": "Congressional Record", "BILLS": "Congressional bills", "CRPT": "Congressional reports",
    "CHRG": "Congressional hearings", "PLAW": "Public laws", "FR": "Federal Register", "CFR": "Code of Federal Regulations",
    "USCOURTS": "U.S. court opinions", "GAOREPORTS": "GAO reports", "CDOC": "Congressional documents",
    "CPRT": "Committee prints", "BUDGET": "U.S. budget", "ERP": "Economic Report of the President",
}


def search_govinfo(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """GovInfo (GPO): bills, Congressional Record, reports, hearings, laws. api.data.gov key."""
    q = f"{query} publishdate:range({_since(src, 6)}-01-01,)"
    if src.params.get("collections"):
        q += " collection:(" + " OR ".join(src.params["collections"]) + ")"
    resp = _request(src, client, "https://api.govinfo.gov/search", method="POST", params={"api_key": _key(src)},
                    json={"query": q, "pageSize": min(limit, 10), "offsetMark": "*",
                          "sorts": [{"field": "score", "sortOrder": "DESC"}]})
    items = []
    for r in resp.json().get("results", []):
        pkg, granule = r.get("packageId"), r.get("granuleId")
        if not pkg or not r.get("title"):
            continue
        url = f"https://www.govinfo.gov/app/details/{pkg}" + (f"/{granule}" if granule else "")
        collection = GOVINFO_COLLECTIONS.get(r.get("collectionCode", ""), r.get("collectionCode", "GovInfo"))
        items.append(Item(
            source_id=src.id, url=url, title=clean_text(r["title"], 300),
            summary=f"{collection}, {r.get('dateIssued', '')}. {clean_text(r.get('governmentAuthor', [''])[0] if isinstance(r.get('governmentAuthor'), list) else '', 120)}".strip(),
            publisher=f"GovInfo: {collection}", published=_iso(r.get("dateIssued")), kind=src.item_kind,
        ))
    return items


def search_regulations(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """Rulemaking documents on regulations.gov (proposed and final rules, notices). api.data.gov key."""
    resp = _request(src, client, "https://api.regulations.gov/v4/documents", params={
        "api_key": _key(src), "filter[searchTerm]": " ".join(keywords(query, 4)) or query, "page[size]": "25",
        "filter[documentType]": src.params.get("document_types", "Proposed Rule,Rule,Notice"),
        "filter[postedDate][ge]": f"{_since(src, 3)}-01-01", "sort": "-postedDate"})
    items = []
    for d in resp.json().get("data", []):
        a = d.get("attributes") or {}
        if not a.get("title"):
            continue
        open_ = " Open for comment." if a.get("openForComment") else ""
        items.append(Item(
            source_id=src.id, url=f"https://www.regulations.gov/document/{d['id']}", title=clean_text(a["title"], 300),
            summary=f"{a.get('documentType', 'Document')} from {a.get('agencyId', 'a federal agency')}, docket "
                    f"{a.get('docketId', '?')}.{open_}",
            publisher=f"Regulations.gov ({a.get('agencyId', '')})", published=_iso(a.get("postedDate")),
            kind=src.item_kind,
        ))
    return titled(items, query)[:limit]


def search_openstates(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """State legislation from Open States (Plural Policy); params.jurisdiction defaults to tx."""
    jurisdiction = src.params.get("jurisdiction", "tx")
    resp = _request(src, client, "https://v3.openstates.org/bills", headers={"X-API-KEY": _key(src)}, params={
        "jurisdiction": jurisdiction, "q": " ".join(keywords(query, 4)) or query, "per_page": "20",
        "sort": "latest_action_desc", "include": "abstracts"})
    items = []
    for b in resp.json().get("results", []):
        if not b.get("openstates_url"):
            continue
        abstract = " ".join(a.get("abstract", "") for a in (b.get("abstracts") or [])[:1])
        items.append(Item(
            source_id=src.id, url=b["openstates_url"], title=f"{b.get('identifier', '')}: {clean_text(b.get('title'), 260)}",
            summary=clean_text(f"{abstract} Session {b.get('session', '?')}. Latest action "
                               f"{b.get('latest_action_date', '?')}: {b.get('latest_action_description', '?')}.", 700),
            publisher=f"{(b.get('jurisdiction') or {}).get('name', jurisdiction.upper())} Legislature (Open States)",
            published=_iso(b.get("latest_action_date")), kind=src.item_kind,
        ))
    place = tuple(items[0].publisher.split(" Legislature")[0].split()) if items else ()
    return titled(items, query, ignore=place + ("legislature", "bill", "bills", "law"))[:limit]


def search_legiscan(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """Bills from LegiScan full-text search; params.state defaults to US (Congress)."""
    state = src.params.get("state", "US")
    resp = _request(src, client, "https://api.legiscan.com/", params={
        "key": _key(src), "op": "getSearch", "state": state, "query": query})
    data = resp.json()
    if data.get("status") != "OK":
        raise ValueError(f"LegiScan: {(data.get('alert') or {}).get('message', data.get('status'))}")
    hits = [v for k, v in (data.get("searchresult") or {}).items() if k != "summary"]
    hits.sort(key=lambda h: (h.get("relevance", 0), h.get("last_action_date", "")), reverse=True)
    where = "Congress" if state == "US" else f"{state} Legislature"
    items = [Item(
        source_id=src.id, url=h["url"], title=f"{h.get('bill_number', '')}: {clean_text(h.get('title'), 260)}",
        summary=f"{where}. Latest action {h.get('last_action_date', '?')}: {h.get('last_action', '?')}.",
        publisher=f"LegiScan ({where})", published=_iso(h.get("last_action_date")), kind=src.item_kind,
    ) for h in hits[:50] if h.get("url")]
    return titled(items, query, ignore=("congress", "federal", "bill", "bills", "law", "act"))[:limit]


def search_fred(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """Economic data series from FRED, each with its latest value (for the top few)."""
    key = _key(src)
    resp = _request(src, client, "https://api.stlouisfed.org/fred/series/search", params={
        "api_key": key, "search_text": query, "file_type": "json", "limit": str(min(limit, 8)),
        "order_by": "search_rank"})
    items = []
    for n, s in enumerate(resp.json().get("seriess", [])):
        if s.get("observation_end", "") < f"{_since(src, 2)}":
            continue  # discontinued series
        latest = ""
        if n < int(src.params.get("values", 3)):
            obs = _request(src, client, "https://api.stlouisfed.org/fred/series/observations", params={
                "api_key": key, "series_id": s["id"], "file_type": "json", "sort_order": "desc", "limit": "1"})
            o = (obs.json().get("observations") or [{}])[0]
            if o.get("value") not in (None, "."):
                latest = f"Latest: {o['value']} ({s.get('units_short') or s.get('units', '')}) for {o.get('date')}. "
        items.append(Item(
            source_id=src.id, url=f"https://fred.stlouisfed.org/series/{s['id']}", title=clean_text(s.get("title"), 300),
            summary=f"{latest}{s.get('frequency', '')}, {s.get('seasonal_adjustment_short', '')}, "
                    f"{s.get('observation_start', '')} to {s.get('observation_end', '')}.",
            publisher="FRED (St. Louis Fed)", published=_iso(s.get("last_updated", "").replace(" ", "T")[:19] or None),
            kind=src.item_kind,
        ))
    return items


def search_courtlistener(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """Court opinions from CourtListener (Free Law Project), newest ten years by default."""
    resp = _request(src, client, "https://www.courtlistener.com/api/rest/v4/search/",
                    headers={"Authorization": f"Token {_key(src)}"},
                    params={"q": query, "type": "o", "order_by": "score desc",
                            "filed_after": f"{_since(src, 10)}-01-01"})
    items = []
    for r in resp.json().get("results", [])[:limit]:
        if not r.get("absolute_url"):
            continue
        snippet = " ".join(clean_text(o.get("snippet"), 400) for o in (r.get("opinions") or [])[:1] if o.get("snippet"))
        items.append(Item(
            source_id=src.id, url="https://www.courtlistener.com" + r["absolute_url"],
            title=clean_text(r.get("caseName"), 300),
            summary=clean_text(f"{r.get('court', 'Court')}, filed {r.get('dateFiled', '?')}. {snippet}", 700),
            publisher=r.get("court") or "CourtListener", published=_iso(r.get("dateFiled")), kind=src.item_kind,
        ))
    return items


def search_guardian(src: Source, query: str, client: httpx.Client, limit: int) -> list[Item]:
    """Guardian Open Platform article search: every keyword, newest relevant first."""
    words = keywords(query, 4) or [query]
    resp = _request(src, client, "https://content.guardianapis.com/search", params={
        "api-key": _key(src), "q": " AND ".join(words), "page-size": "20",
        "order-by": "relevance", "show-fields": "trailText,byline",
        "from-date": f"{_since(src, 2)}-01-01"})
    items = []
    for r in resp.json().get("response", {}).get("results", []):
        fields = r.get("fields") or {}
        items.append(Item(
            source_id=src.id, url=r["webUrl"], title=clean_text(r.get("webTitle"), 300),
            summary=clean_text(fields.get("trailText"), 600), publisher="The Guardian",
            published=_iso(r.get("webPublicationDate")), kind=src.item_kind,
        ))
    return titled(items, query)[:limit]


SEARCHERS: dict[str, Callable[[Source, str, httpx.Client, int], list[Item]]] = {
    "wordpress": search_wordpress,
    "socrata": search_socrata,
    "openalex": search_openalex,
    "doaj": search_doaj,
    "arxiv": search_arxiv,
    "govinfo": search_govinfo,
    "regulations": search_regulations,
    "openstates": search_openstates,
    "legiscan": search_legiscan,
    "fred": search_fred,
    "courtlistener": search_courtlistener,
    "guardian": search_guardian,
}


GOOGLE_BATCH = "https://news.google.com/_/DotsSplashUi/data/batchexecute"


def resolve_google_news(url: str, client: httpx.Client) -> str:
    """Google News RSS links are opaque redirects; ask Google for the publisher URL.

    Uses the same request the Google News web page makes. Returns the input on failure.
    """
    article_id = urlsplit(url).path.rstrip("/").split("/")[-1]
    page = client.get(f"https://news.google.com/articles/{article_id}")
    if page.status_code == 429 or "/sorry/" in str(page.url):
        raise RateLimited("Google News is rate limiting link resolution")
    sig = re.search(r'data-n-a-sg="([^"]+)"', page.text)
    ts = re.search(r'data-n-a-ts="([^"]+)"', page.text)
    if not (sig and ts):
        return url
    inner = ["garturlreq", [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None,
                             None, None, None, 0, 1], "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
             article_id, int(ts.group(1)), sig.group(1)]
    payload = json.dumps([[["Fbv4je", json.dumps(inner), None, "generic"]]])
    resp = client.post(GOOGLE_BATCH, data={"f.req": payload})
    resp.raise_for_status()
    data = json.loads(resp.text.split("\n\n", 1)[-1])
    resolved = json.loads(data[0][2])[1]
    return resolved if isinstance(resolved, str) and resolved.startswith("http") else url


class RateLimited(RuntimeError):
    pass


def resolve_links(items: list[Item], client: httpx.Client, limit: int, workers: int = 3) -> tuple[int, int]:
    """Replace Google News redirect links with publisher URLs for up to `limit` items.

    Returns (resolved, unresolved). Stops early once Google starts rate limiting.
    """
    targets = [i for i in items if urlsplit(i.url).netloc == "news.google.com"][:limit]
    blocked = False

    def run(item: Item):
        nonlocal blocked
        if blocked:
            return item, item.url
        try:
            return item, resolve_google_news(item.url, client)
        except RateLimited:
            blocked = True
            return item, item.url
        except Exception:  # noqa: BLE001 - keep the redirect link; it still works in a browser
            return item, item.url

    resolved = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for item, url in pool.map(run, targets):
            if url != item.url:
                item.url, item.id = url, item_id(url)
                resolved += 1
    return resolved, len(targets) - resolved


PROVIDERS: dict[str, Provider] = {
    "bing_news": bing_news,
    "google_news": google_news,
    "wikipedia": wikipedia,
    "federal_register": federal_register,
    "hacker_news": hacker_news,
}

_TERM = re.compile(r'"([^"]+)"|(\S+)')


def store_search(db: Path, query: str, limit: int) -> list[Item]:
    """Search what the engine already collected from your configured (incl. private) sources."""
    terms = [a or b for a, b in _TERM.findall(query)]
    terms = [t for t in terms if len(t) > 2 and t.lower() not in {"the", "and", "for", "with"}]
    store = Store(db)
    try:
        return store.search(terms, limit)
    finally:
        store.close()


def run(
    query: str, providers: list[str], client: httpx.Client, limit: int, db: Path | None = None,
    sources: list[Source] | None = None, source_limit: int = 5,
) -> tuple[list[Item], dict[str, str]]:
    """Run one query across providers and searchable sources concurrently.

    Failures are reported, never fatal.
    """
    items: list[Item] = []
    errors: dict[str, str] = {}
    by_id = {s.id: s for s in sources or []}

    def call(name: str):
        try:
            if name == "store":
                return name, store_search(db, query, limit) if db else []
            if name in by_id:
                src = by_id[name]
                return name, SEARCHERS[src.kind](src, query, client, source_limit)
            return name, PROVIDERS[name](query, client, limit)
        except Exception as exc:  # noqa: BLE001
            return name, exc

    names = list(providers) + list(by_id)
    with ThreadPoolExecutor(max_workers=min(16, len(names)) or 1) as pool:
        for name, result in pool.map(call, names):
            if isinstance(result, Exception):
                errors[name] = f"{type(result).__name__}: {result}"
            else:
                items.extend(result)
    return items, errors
