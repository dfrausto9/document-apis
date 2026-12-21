"""Free Paper Finder: legal, free-to-read copies of research papers.

Searches two open indexes and only ever links to copies the author, journal or a
repository made free:

- OpenAlex (which runs Unpaywall): every subject. Its data is CC0. Needs a free key in
  OPENALEX_API_KEY; a search costs $0.001 and the free key includes $1 a day.
- Europe PMC: health and life sciences. Free, no key.

Nothing is hosted or copied here. Results are links to where the paper already lives.
"""
import asyncio
import logging
import os
import re
from html import unescape
from urllib.parse import quote, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Query

from . import sources
from .cache import TTLCache

log = logging.getLogger("bookfinder.papers")
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines print full URLs, including the API key
router = APIRouter(prefix="/papers", tags=["Free Paper Finder"])

OPENALEX = "https://api.openalex.org/works"
EUROPEPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
FIELDS = ("id,doi,display_name,publication_year,type,language,authorships,primary_location,"
          "best_oa_location,open_access,cited_by_count,is_retracted")
DOI = re.compile(r"^10\.\d{4,9}/\S+$")

# Never link to shadow libraries, even if an index lists one by mistake.
BLOCKED = re.compile(r"(^|\.)(sci-hub|libgen|library\.lol|annas-archive|z-lib(rary)?|1lib|singlelogin)\b", re.I)

VERSIONS = {"publishedVersion": "Published version", "acceptedVersion": "Accepted manuscript",
            "submittedVersion": "Preprint"}

search_cache = TTLCache(ttl_seconds=12 * 3600, max_items=800)
doi_cache = TTLCache(ttl_seconds=24 * 3600, max_items=800)


def clean_doi(value: str | None) -> str | None:
    """'https://doi.org/10.1/ABC' or 'doi:10.1/ABC' -> '10.1/abc'. None when it isn't a DOI."""
    v = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", (value or "").strip(), flags=re.I).lower()
    return v if DOI.match(v) else None


def plain_title(value: str | None) -> str:
    """Titles can hold HTML, sometimes escaped twice (&lt;sub&gt;2&lt;/sub&gt;). Keep the words only."""
    text = value or ""
    for _ in range(3):
        text = unescape(text)
    text = re.sub(r"<[^>]{0,200}>", "", text)
    return re.sub(r"\s+", " ", text).strip()


def safe_link(url: str | None) -> str | None:
    """Only web links, and never a shadow library."""
    try:
        parts = urlsplit(url or "")
        host = parts.hostname or ""
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host or BLOCKED.search(host):
        return None
    return url


def normalize_openalex(w: dict) -> dict | None:
    if w.get("is_retracted") or not w.get("display_name"):
        return None
    primary = w.get("primary_location") or {}
    journal = primary.get("source") or {}
    if journal.get("is_suspected_hijacked"):
        return None
    best = w.get("best_oa_location") or {}
    host = best.get("source") or {}
    pdf, page = safe_link(best.get("pdf_url")), safe_link(best.get("landing_page_url"))
    doi = clean_doi(w.get("doi"))
    names = [(a.get("author") or {}).get("display_name") or a.get("raw_author_name") for a in w.get("authorships") or []]
    return {
        "title": plain_title(w["display_name"]),
        "authors": [n for n in names if n][:9],
        "year": w.get("publication_year"),
        "journal": journal.get("display_name"),
        "type": w.get("type"),
        "doi": doi,
        "free": bool(pdf or page),
        "read_url": page or pdf,
        "pdf_url": pdf,
        "free_copy": {
            "where": host.get("display_name"),
            "version": VERSIONS.get(best.get("version")),
            "license": best.get("license"),
        } if pdf or page else None,
        "cited_by": w.get("cited_by_count") or 0,
        "found_in": ["OpenAlex"],
    }


def normalize_europepmc(r: dict) -> dict | None:
    title = plain_title(r.get("title")).rstrip(".")
    pmcid = r.get("pmcid")
    if not title or not pmcid or not re.fullmatch(r"PMC\d+", pmcid):
        return None
    journal = ((r.get("journalInfo") or {}).get("journal") or {}).get("title") or r.get("journalTitle")
    year = str(r.get("pubYear") or "")
    return {
        "title": title,
        "authors": [a.strip() for a in (r.get("authorString") or "").rstrip(".").split(",") if a.strip()][:9],
        "year": int(year) if year.isdigit() else None,
        "journal": journal,
        "type": "article",
        "doi": clean_doi(r.get("doi")),
        "free": True,
        "read_url": f"https://europepmc.org/articles/{pmcid}",
        "pdf_url": f"https://europepmc.org/articles/{pmcid}?pdf=render" if r.get("hasPDF") == "Y" else None,
        "free_copy": {"where": "Europe PMC", "version": None,
                      "license": (r.get("license") or "").replace(" ", "-") or None},
        "cited_by": r.get("citedByCount") or 0,
        "found_in": ["Europe PMC"],
    }


def _openalex_params(extra: dict) -> dict:
    key = os.getenv("OPENALEX_API_KEY", "").strip()
    return {**extra, **({"api_key": key} if key else {})}


async def search_openalex(http, q: str, author: str | None, year_from, year_to, limit: int) -> list[dict]:
    filters = ["is_oa:true", "is_retracted:false"]
    if author:
        filters.append("raw_author_name.search:" + re.sub(r"[,|:!]+", " ", author).strip())
    if year_from:
        filters.append(f"from_publication_date:{year_from}-01-01")
    if year_to:
        filters.append(f"to_publication_date:{year_to}-12-31")
    params = {"filter": ",".join(filters), "per_page": limit, "select": FIELDS}
    if q:
        params["search"] = q
    r = await http.get(OPENALEX, params=_openalex_params(params))
    r.raise_for_status()
    found = (normalize_openalex(w) for w in r.json().get("results", []))
    return [p for p in found if p and p["free"]]


async def search_europepmc(http, q: str, author: str | None, year_from, year_to, limit: int) -> list[dict]:
    # Keep letters and numbers only, so typed text can't turn into search operators.
    words = lambda s: " ".join(re.findall(r"[^\W_]+(?:[-'][^\W_]+)*", s or ""))
    parts = [f"({words(q).lower()})"] if words(q) else []
    if words(author):
        parts.append(f'AUTH:"{words(author)}"')
    if not parts:
        return []
    parts += ["OPEN_ACCESS:y", "IN_EPMC:y"]
    if year_from or year_to:
        parts.append(f"PUB_YEAR:[{year_from or 1500} TO {year_to or 3000}]")
    r = await http.get(EUROPEPMC, params={"query": " AND ".join(parts), "format": "json",
                                         "resultType": "core", "pageSize": limit})
    r.raise_for_status()
    found = (normalize_europepmc(x) for x in (r.json().get("resultList") or {}).get("result", []))
    return [p for p in found if p]


def merge(groups: list[list[dict]]) -> list[dict]:
    """Take turns between the indexes and fold copies of the same paper into one."""
    out, by_key = [], {}
    for i in range(max((len(g) for g in groups), default=0)):
        for g in groups:
            if i >= len(g):
                continue
            p = g[i]
            title = re.sub(r"[\W_]+", "", p["title"].lower())
            keys = [k for k in (p["doi"], f"{title}|{p['year']}") if k]
            same = next((by_key[k] for k in keys if k in by_key), None)
            if same:
                same["pdf_url"] = same["pdf_url"] or p["pdf_url"]
                same["doi"] = same["doi"] or p["doi"]
                same["found_in"] = list(dict.fromkeys(same["found_in"] + p["found_in"]))
                p = same
            else:
                out.append(p)
            for k in keys:
                by_key.setdefault(k, p)
    return out


async def find(q: str, author: str | None = None, year_from: int | None = None,
               year_to: int | None = None, limit: int = 9) -> dict:
    q, author = q.strip(), (author or "").strip() or None
    if not q and not author:
        raise HTTPException(400, "Add a search with q= (title, topic or DOI) or author=.")
    if year_from and year_to and year_from > year_to:
        raise HTTPException(400, "year_from has to be the same as or before year_to.")
    doi = clean_doi(q)
    if doi:
        paper = await by_doi(doi)
        return {"query": {"q": q, "author": author, "year_from": year_from, "year_to": year_to},
                "count": 1, "sources": {"OpenAlex": "1 found"}, "results": [paper]}

    key = f"{q.lower()}|{(author or '').lower()}|{year_from}|{year_to}|{limit}"
    if cached := search_cache.get(key):
        return cached
    names = ["OpenAlex", "Europe PMC"]
    async with sources.client() as http:
        outcomes = await asyncio.gather(
            search_openalex(http, q, author, year_from, year_to, limit),
            search_europepmc(http, q, author, year_from, year_to, limit), return_exceptions=True)
    status, groups = {}, []
    for name, res in zip(names, outcomes):
        if isinstance(res, Exception):
            # Not the exception text: an httpx error includes the URL, which holds the API key.
            log.warning("%s failed: %s %s", name, type(res).__name__,
                        res.response.status_code if isinstance(res, httpx.HTTPStatusError) else "")
            status[name] = "unavailable"
            groups.append([])
        else:
            status[name] = f"{len(res)} found"
            groups.append(res)
    if all(v == "unavailable" for v in status.values()):
        raise HTTPException(503, "The paper indexes didn't answer just now. Please try again in a minute.")
    results = merge(groups)[:limit]
    body = {"query": {"q": q, "author": author, "year_from": year_from, "year_to": year_to},
            "count": len(results), "sources": status, "results": results}
    if "unavailable" not in status.values():
        search_cache.set(key, body)
    return body


async def by_doi(value: str) -> dict:
    doi = clean_doi(value)
    if not doi:
        raise HTTPException(400, "That doesn't look like a DOI. They start with 10., like 10.1126/science.1063049.")
    if cached := doi_cache.get(doi):
        return cached
    try:
        async with sources.client() as http:
            r = await http.get(f"{OPENALEX}/doi:{quote(doi, safe='/')}", params=_openalex_params({"select": FIELDS}))
            if r.status_code == 404:
                raise HTTPException(404, "No paper found with that DOI.")
            r.raise_for_status()
            work = r.json()
    except httpx.HTTPError as e:
        log.warning("DOI lookup failed: %s", type(e).__name__)
        raise HTTPException(503, "The paper index didn't answer just now. Please try again in a minute.")
    if work.get("is_retracted"):
        raise HTTPException(410, "This paper was retracted, so it isn't offered here.")
    paper = normalize_openalex(work)
    if not paper:
        raise HTTPException(404, "No paper found with that DOI.")
    if not paper["free"]:
        paper["no_free_copy"] = ("No free legal copy is listed yet. Try your library, or email the authors: "
                                 "many are allowed to share a copy.")
    doi_cache.set(doi, paper)
    return paper


@router.get("/search")
async def search_papers(
    q: str = Query("", max_length=300, description="Title, topic or DOI, e.g. 'sleep and memory'"),
    author: str | None = Query(None, max_length=120, description="Author name, e.g. 'Jerome Siegel'"),
    year_from: int | None = Query(None, ge=1500, le=2100, description="Published in or after this year"),
    year_to: int | None = Query(None, ge=1500, le=2100, description="Published in or before this year"),
    limit: int = Query(9, ge=1, le=30, description="Results to return (default 9)"),
):
    """Free, legal copies of research papers. Every result can be read without paying."""
    return await find(q, author, year_from, year_to, limit)


@router.get("/doi/{doi:path}")
async def paper_by_doi(doi: str):
    """Is there a free, legal copy of this exact paper?"""
    return await by_doi(doi)
