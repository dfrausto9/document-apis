"""Public Domain Book Finder API

Search 3 free, legal libraries at once (Project Gutenberg, Open Library / Internet Archive,
LibriVox) and read public-domain books as clean text: no ads, no pop-ups, no sign-in.
"""
import asyncio
import contextlib
import logging
import os
import re
import unicodedata

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from . import gutenberg, sources
from .cache import TTLCache
from .textclean import clean_book
from .pdf_reader import router as pdf_router
from .summarizer import router as summarize_router
from .shelf import router as shelf_router
from .recommend_api import router as recommend_router
from .papers import router as papers_router
from . import find_page, usage_log
from .mcp_server import build_app as build_mcp_app, mcp

log = logging.getLogger("bookfinder")
logging.basicConfig(level=logging.INFO)


async def warm_catalog():
    """Download the Project Gutenberg catalog in the background so the first search is fast."""
    async def _load():
        try:
            async with sources.client() as http:
                await gutenberg.load_catalog(http)
        except Exception as e:
            log.warning("Catalog warm-up failed (will retry on first search): %s", e)
    asyncio.create_task(_load())


mcp_app = build_mcp_app()  # builds mcp.session_manager, which the lifespan below runs


@contextlib.asynccontextmanager
async def lifespan(_app):
    await warm_catalog()
    async with mcp.session_manager.run():
        yield


app = FastAPI(
    lifespan=lifespan,
    title="Public Domain Book Finder",
    version="1.0.0",
    description="Find free, legal, public-domain books and audiobooks across 3 libraries, "
                "and read them as clean, ad-free text.",
)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "PATCH", "DELETE"], allow_headers=["*"])
app.include_router(pdf_router)
app.include_router(summarize_router)
app.include_router(shelf_router)
app.include_router(recommend_router)
app.include_router(papers_router)
app.include_router(find_page.router)
app.mount("/mcp", mcp_app)  # MCP server: tool calls go back out through RapidAPI with the caller's key

PROXY_SECRET = os.getenv("RAPIDAPI_PROXY_SECRET", "")
OPEN_PATHS = {"/", "/health", "/docs", "/openapi.json", "/redoc", "/icon.png", "/robots.txt"} | find_page.PATHS

search_cache = TTLCache(ttl_seconds=6 * 3600, max_items=800)
book_cache = TTLCache(ttl_seconds=24 * 3600, max_items=800)
text_cache = TTLCache(ttl_seconds=24 * 3600, max_items=40)  # whole books are big; keep fewer

SOURCES = {
    "gutenberg": sources.search_gutenberg,
    "openlibrary": sources.search_openlibrary,
    "librivox": sources.search_librivox,
}


@app.middleware("http")
async def rapidapi_guard(request: Request, call_next):
    """When RAPIDAPI_PROXY_SECRET is set, only requests coming through RapidAPI are allowed.

    Each RapidAPI listing has its own secret, so several can be given, separated by commas.
    """
    allowed = {s.strip() for s in PROXY_SECRET.split(",") if s.strip()}
    path = request.url.path
    # /mcp is open because every MCP tool call goes back out through RapidAPI with the caller's own key.
    is_mcp = path == "/mcp" or path.startswith("/mcp/")
    if path == "/mcp":
        # Serve /mcp directly instead of redirecting to /mcp/ (some MCP clients don't follow redirects).
        request.scope["path"] = "/mcp/"
        request.scope["raw_path"] = b"/mcp/"
    # Directories and AI apps probe /.well-known/; a plain 404 tells them more than "refused".
    is_public = path in OPEN_PATHS or path.startswith("/.well-known/")
    if allowed and not is_public and not is_mcp:
        if request.headers.get("X-RapidAPI-Proxy-Secret") not in allowed:
            return JSONResponse({"error": "Please call this API through RapidAPI."}, status_code=403)
    return await call_next(request)


def _from_rapidapi(request: Request) -> bool:
    """Did this request come through the RapidAPI proxy?"""
    allowed = {s.strip() for s in PROXY_SECRET.split(",") if s.strip()}
    given = request.headers.get("X-RapidAPI-Proxy-Secret")
    return given in allowed if allowed else given is not None


@app.middleware("http")
async def rest_usage_log(request: Request, call_next):
    """Added after rapidapi_guard, so it wraps it. See usage_log.py."""
    if not _from_rapidapi(request) or request.url.path in OPEN_PATHS:
        return await call_next(request)
    return await usage_log.log_rest(request, call_next)


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.split(r"[:;(\[]", s)[0].strip()
    s = re.sub(r",\s*(the|a|an)$", "", s)  # "Sample Way, The"
    s = re.sub(r"^(the|a|an)\s+", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def _surname(book: dict) -> str:
    if not book["authors"]:
        return ""
    name = book["authors"][0]["name"] or ""
    last = name.split(",")[0] if "," in name else (name.split() or [""])[-1]
    return _norm(last)


def merge_results(groups: list[list[dict]]) -> list[dict]:
    """Interleave the sources and fold duplicates (same title + author) into one result.
    The first copy found becomes the main entry; the others are listed under also_available."""
    merged: dict[str, dict] = {}
    order: list[str] = []
    longest = max((len(g) for g in groups), default=0)
    for i in range(longest):
        for g in groups:
            if i >= len(g):
                continue
            b = g[i]
            key = f"{_norm(b['title'])}|{_surname(b)}"
            if key in merged:
                main = merged[key]
                main.setdefault("also_available", []).append(
                    {"id": b["id"], "source": b["source"], "kind": b["kind"], "read_online": b["read_online"]}
                )
                if not main.get("cover") and b.get("cover"):
                    main["cover"] = b["cover"]
            else:
                merged[key] = dict(b)
                order.append(key)
    out = []
    for k in order:
        b = merged[k]
        b.setdefault("also_available", [])
        out.append(b)
    return out


@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {
        "name": "Public Domain Book Finder",
        "endpoints": {
            "/search": "Search 3 free libraries at once. ?q=tao te ching&type=all&limit=9",
            "/book/{id}": "Details and every free format for one book, e.g. /book/gutenberg:216",
            "/read/{id}": "Clean, ad-free reading pages, e.g. /read/gutenberg:216?page=1",
            "/shelf": "Your saved lists: /shelf, /shelf/lists, /shelf/books",
            "/recommend/{id}": "Books like this one, e.g. /recommend/gutenberg:216",
            "/shelf/recommendations": "Read next: picks based on your shelf",
            "/papers/search": "Free, legal copies of research papers. ?q=sleep and memory",
            "/papers/doi/{doi}": "Is there a free copy of this exact paper?",
            "/find": "Free search page for books and papers",
            "/pdf/read, /pdf/chapters, /pdf/info": "Clean PDF Reader",
            "/summarize/text, /summarize/url, /summarize/file": "Doc Summarizer",
        },
        "sources": ["Project Gutenberg", "Open Library / Internet Archive (public access only)", "LibriVox"],
    }


ICON = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "icon.png")


@app.get("/icon.png", include_in_schema=False)
async def icon():
    """The server icon shown in MCP directories and AI apps."""
    return FileResponse(ICON, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/robots.txt", include_in_schema=False)
async def robots():
    return PlainTextResponse("User-agent: *\nAllow: /\n")


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"ok": True, "gutenberg_books": gutenberg.catalog_size()}


@app.get("/search")
async def search(
    q: str = Query("", max_length=200, description="Title, keywords or topic, e.g. 'jaguar myths'"),
    author: str | None = Query(None, max_length=120, description="Author name, e.g. 'Lao Tzu'"),
    language: str | None = Query(None, max_length=20, description="Language code or name: en, es, fr…"),
    type: str = Query("all", pattern="^(all|text|audio)$", description="text = books, audio = audiobooks"),
    source: str = Query("all", description="all, or any of: gutenberg, openlibrary, librivox (comma separated)"),
    limit: int = Query(9, ge=1, le=30, description="Results to return (default 9)"),
):
    q = q.strip()
    if not q and not (author and author.strip()):
        raise HTTPException(400, "Add a search with q= (title or topic) or author=.")

    wanted = list(SOURCES) if source == "all" else [s.strip().lower() for s in source.split(",") if s.strip()]
    bad = [s for s in wanted if s not in SOURCES]
    if bad:
        raise HTTPException(400, f"Unknown source: {', '.join(bad)}. Use gutenberg, openlibrary or librivox.")
    if type == "audio":
        wanted = [s for s in wanted if s == "librivox"]
    elif type == "text":
        wanted = [s for s in wanted if s != "librivox"]
    if not wanted:
        raise HTTPException(400, "That type and source don't match (audiobooks only come from librivox).")

    key = f"{q.lower()}|{(author or '').lower()}|{language}|{type}|{','.join(wanted)}|{limit}"
    cached = search_cache.get(key)
    if cached:
        return cached

    status: dict[str, str] = {}
    async with sources.client() as http:
        tasks = [SOURCES[s](http, q, author, language, limit) for s in wanted]
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    groups = []
    for name, res in zip(wanted, outcomes):
        if isinstance(res, Exception):
            log.warning("source %s failed: %s: %s", name, res.__class__.__name__, res)
            status[name] = "unavailable"
            groups.append([])
        else:
            status[name] = f"{len(res)} found"
            groups.append(res)

    if all(v == "unavailable" for v in status.values()):
        raise HTTPException(503, "The free libraries didn't answer just now. Please try again in a minute.")

    results = merge_results(groups)[:limit]
    body = {"query": {"q": q, "author": author, "language": language, "type": type},
            "count": len(results), "sources": status, "results": results}
    if "unavailable" not in status.values():
        search_cache.set(key, body)
    return body


def _split_id(book_id: str) -> tuple[str, str]:
    if ":" not in book_id:
        raise HTTPException(400, "Use an id from /search, like gutenberg:216 or librivox:419.")
    src, raw = book_id.split(":", 1)
    if src not in SOURCES or not raw:
        raise HTTPException(400, "Unknown id. Ids start with gutenberg:, openlibrary: or librivox:.")
    return src, raw


async def _lookup(src: str, raw: str) -> dict:
    cached = book_cache.get(f"{src}:{raw}")
    if cached:
        return cached
    try:
        async with sources.client() as http:
            if src == "gutenberg":
                if not raw.isdigit():
                    raise HTTPException(400, "Gutenberg ids are numbers, like gutenberg:216.")
                book = await sources.get_gutenberg(http, int(raw))
            elif src == "openlibrary":
                book = await sources.get_openlibrary(http, raw)
            else:
                book = await sources.get_librivox(http, raw)
    except (httpx.HTTPError, RuntimeError) as e:
        log.warning("lookup %s:%s failed: %s: %s", src, raw, type(e).__name__, e)
        raise HTTPException(503, "That library didn't answer just now. Please try again in a minute.")
    if book and book.get("_copyrighted"):
        raise HTTPException(451, "This title is still under copyright, so it isn't offered here.")
    if not book:
        raise HTTPException(404, "No free, public-domain book found with that id.")
    book_cache.set(f"{src}:{raw}", book)
    return book


@app.get("/book/{book_id}")
async def book(book_id: str):
    src, raw = _split_id(book_id)
    return await _lookup(src, raw)


@app.get("/read/{book_id}")
async def read(
    book_id: str,
    page: int = Query(1, ge=1, description="Page number"),
    words_per_page: int = Query(900, ge=200, le=5000, description="About how many words per page"),
    format: str = Query("paragraphs", pattern="^(paragraphs|text)$", description="paragraphs (list) or text (one string)"),
    chapter: int | None = Query(None, ge=1, description="Jump to the start of this chapter (1 = first chapter), skipping title pages and prefaces"),
):
    src, raw = _split_id(book_id)
    if src != "gutenberg":
        info = await _lookup(src, raw)
        raise HTTPException(
            422,
            f"The clean reader works with Project Gutenberg books. Read this one free at {info['read_online']}",
        )
    info = await _lookup(src, raw)

    cleaned = text_cache.get(f"{raw}|{words_per_page}")
    if cleaned is None:
        try:
            async with sources.client() as http:
                text = await sources.fetch_gutenberg_text(http, int(raw), info["downloads"].get("txt"))
        except RuntimeError as e:
            log.warning("text download for gutenberg:%s failed: %s", raw, e)
            raise HTTPException(503, "Couldn't download that book's text just now. Please try again soon.")
        cleaned = clean_book(text, words_per_page)
        text_cache.set(f"{raw}|{words_per_page}", cleaned)

    pages = cleaned["pages"]
    total = len(pages)
    chapters = cleaned["chapters"]
    start = 0
    if chapter is not None:
        if not chapters:
            raise HTTPException(404, "No chapters were found in this book. Use page= instead.")
        if chapter > len(chapters):
            raise HTTPException(404, f"This book has {len(chapters)} chapters.")
        page, start = chapters[chapter - 1]["page"], chapters[chapter - 1].get("start", 0)
    if page > total:
        raise HTTPException(404, f"This book has {total} pages.")
    content = pages[page - 1][start:]
    return {
        "id": book_id,
        "title": info["title"],
        "authors": [a["name"] for a in info["authors"]],
        "page": page,
        "total_pages": total,
        "word_count": cleaned["word_count"],
        "chapter": chapter,
        "chapters": [{"title": c["title"], "page": c["page"]} for c in chapters],
        "content": content if format == "paragraphs" else "\n\n".join(content),
        "next_page": page + 1 if page < total else None,
        "rights": info["rights"],
    }
