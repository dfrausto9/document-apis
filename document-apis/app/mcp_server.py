"""MCP server for the document APIs.

Lets AI apps (Claude, ChatGPT, Cursor and others) use the Public Domain Book Finder
(books and free research papers), Clean PDF Reader and Doc Summarizer as tools.

Every tool call goes through RapidAPI with the caller's own RapidAPI key, so plans,
usage limits and billing work exactly like normal API traffic. People connect with:

    URL:    https://<your-render-app>.onrender.com/mcp
    Header: X-RapidAPI-Key: <their RapidAPI key>
"""
import os
import re
from urllib.parse import quote
from typing import Annotated, Any, Literal

import httpx
from fastapi import HTTPException
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon, ToolAnnotations
from pydantic import Field

from . import free_tier, usage_log

BOOKS_HOST = os.getenv("RAPIDAPI_HOST_BOOKS", "public-domain-book-finder.p.rapidapi.com")
PDF_HOST = os.getenv("RAPIDAPI_HOST_PDF", "clean-pdf-reader.p.rapidapi.com")
SUMMARIZER_HOST = os.getenv("RAPIDAPI_HOST_SUMMARIZER", "doc-summarizer.p.rapidapi.com")

LISTINGS = {BOOKS_HOST: "public-domain-book-finder", PDF_HOST: "clean-pdf-reader",
            SUMMARIZER_HOST: "doc-summarizer"}

SIGNUP_HELP = (
    "This tool needs a RapidAPI key. Subscribe to the API on RapidAPI (there is a free Basic plan), "
    "then add your key to this MCP server's connection settings."
)
NOT_SUBSCRIBED = f"Your RapidAPI key isn't subscribed to this API yet. {SIGNUP_HELP}"
PLAN_LIMIT = "You've reached your plan's limit on RapidAPI. Upgrading your plan raises it."


def pricing_url(host: str) -> str:
    return f"https://rapidapi.com/RecipeScraperPro/api/{LISTINGS[host]}/pricing"


def signup_help(host: str, why: str = "") -> str:
    # Ends with SIGNUP_HELP: that is how the usage log recognises a "no key" answer.
    return f"{why} Plans and prices: {pricing_url(host)} . {SIGNUP_HELP}".strip()

mcp = MCPServer(
    name="Document APIs",
    title="Free Books, Papers, PDF Reader and Summarizer",
    description="Find free public-domain books and free, legal research papers, read PDFs as clean text, and summarize documents.",
    instructions=(
        "Use search_books to find free, legal public-domain books and audiobooks, then get_book or "
        "read_book with the id it returns (like gutenberg:1342). Use recommend_books for 'what should I "
        "read next'. Use search_papers to find free, legal copies of research papers by topic, title or "
        "author, and check_paper with a DOI to see if one exact paper has a free copy. Use read_pdf, pdf_chapters and pdf_info for PDF links. Use summarize_text or "
        "summarize_url to summarize writing. Without a RapidAPI key, search_books, search_papers and "
        "summarize_text allow a few free tries a day; everything else needs a key."
    ),
    version="1.4.0",
    website_url="https://rapidapi.com/RecipeScraperPro/api/public-domain-book-finder",
    icons=[Icon(src="https://document-apis.onrender.com/icon.png", mime_type="image/png", sizes=["256x256"])],
)


def api_key(headers) -> str | None:
    """The caller's RapidAPI key. Accepted under its own header name or the standard ones,
    since some AI apps only allow common header names like X-API-Key or Authorization."""
    auth = headers.get("authorization") or ""
    bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else None
    return headers.get("x-rapidapi-key") or headers.get("x-api-key") or bearer


async def _call(ctx: Context, host: str, method: str, path: str,
                params: dict | None = None, body: dict | None = None) -> dict[str, Any]:
    headers = ctx.headers or {}
    key = api_key(headers)
    if not key:
        return await _call_free(host, path, params, body, headers)
    clean_params = {k: v for k, v in (params or {}).items() if v is not None}
    try:
        async with httpx.AsyncClient(timeout=60) as http:
            r = await http.request(
                method, f"https://{host}{path}", params=clean_params, json=body,
                headers={"X-RapidAPI-Key": key, "X-RapidAPI-Host": host, **usage_log.outgoing_headers()},
            )
    except httpx.HTTPError:
        raise ToolError("The API didn't answer just now. Please try again in a minute.")
    usage_log.saw_response(r.headers)
    try:
        data = r.json()
    except ValueError:
        data = {"error": r.text[:500]}
    if r.status_code >= 400:
        if r.status_code in (401, 403) and "subscribed" in r.text.lower():
            raise ToolError(f"{NOT_SUBSCRIBED} Plans and prices: {pricing_url(host)}")
        if r.status_code == 429:
            raise ToolError(PLAN_LIMIT)
        detail = data.get("detail") or data.get("error") or data.get("message") or data
        raise ToolError(f"Error {r.status_code}: {detail}")
    return data


async def _call_free(host: str, path: str, params: dict | None, body: dict | None, headers) -> dict[str, Any]:
    """No key: answer from the free daily allowance, or say how to get a key."""
    try:
        result, left = await free_tier.serve(path, params, body, headers)
    except free_tier.NotFree as e:
        raise ToolError(signup_help(host, str(e)))
    except HTTPException as e:
        raise ToolError(f"Error {e.status_code}: {e.detail}")
    usage_log.mark_free()
    note = {"left_today": left, "for_more": pricing_url(host)}
    return {**result, "free_tier": note}


# Every tool only reads: nothing is created, changed or deleted. They reach outside
# services (the public libraries, the PDF or page you link), so the world is "open".
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                            idempotent_hint=True, open_world_hint=True)

BookId = Annotated[str, Field(description="A book id from search_books, such as gutenberg:1342, openlibrary:OL66554W or librivox:419.")]
PdfUrl = Annotated[str, Field(description="A public link to a PDF file, starting with https://.")]
Length = Annotated[Literal["short", "medium", "long"], Field(description="How long the summary should be: short (3 sentences), medium (5) or long (8).")]
Mode = Annotated[Literal["extractive", "ai"], Field(description="extractive picks the key sentences (every plan). ai has an AI model write the summary and key points in its own words (Pro and Ultra plans, plus 3 a month on Basic; falls back to extractive otherwise).")]


# Public Domain Book Finder

@mcp.tool(title="Search public-domain books", annotations=READ_ONLY)
async def search_books(
    ctx: Context,
    query: Annotated[str, Field(description="Title, topic or keywords, such as 'pride and prejudice' or 'jaguar myths'. Can be empty if author is given.")] = "",
    author: Annotated[str | None, Field(description="Author name to search for, such as 'Jane Austen'.")] = None,
    language: Annotated[str | None, Field(description="Language code or name to filter by, such as 'en', 'es' or 'French'.")] = None,
    type: Annotated[Literal["all", "text", "audio"], Field(description="'text' for books, 'audio' for audiobooks (LibriVox), or 'all' for both.")] = "all",
    limit: Annotated[int, Field(ge=1, le=30, description="How many results to return, 1 to 30.")] = 9,
) -> dict:
    """Search 3 free, legal libraries at once (Project Gutenberg, Open Library, LibriVox) for
    public-domain books and audiobooks. Give a title, topic or keywords as query, and/or an author.
    Returns ids like gutenberg:1342 for the other tools."""
    return await _call(ctx, BOOKS_HOST, "GET", "/search", {
        "q": query, "author": author, "language": language, "type": type, "limit": max(1, min(limit, 30)),
    })


@mcp.tool(title="Get book details", annotations=READ_ONLY)
async def get_book(ctx: Context, book_id: BookId) -> dict:
    """Details and every free format (text, epub, audio, read-online link) for one book."""
    return await _call(ctx, BOOKS_HOST, "GET", f"/book/{book_id}")


@mcp.tool(title="Read a book", annotations=READ_ONLY)
async def read_book(
    ctx: Context,
    book_id: BookId,
    page: Annotated[int, Field(ge=1, description="Page number to read, starting at 1. Ignored when chapter is given.")] = 1,
    chapter: Annotated[int | None, Field(ge=1, description="Jump straight to this chapter (1 = first chapter), skipping title pages, prefaces and illustration lists. Use chapter=1 to start the story.")] = None,
    words_per_page: Annotated[int, Field(ge=200, le=5000, description="About how many words each page holds, 200 to 5000.")] = 900,
) -> dict:
    """Read a Project Gutenberg book as clean, ad-free text, one page at a time.
    Returns the page text, the chapter list, total_pages and next_page."""
    return await _call(ctx, BOOKS_HOST, "GET", f"/read/{book_id}", {
        "page": max(1, page), "chapter": chapter,
        "words_per_page": max(200, min(words_per_page, 5000)), "format": "text",
    })


@mcp.tool(title="Recommend what to read next", annotations=READ_ONLY)
async def recommend_books(
    ctx: Context,
    book_id: BookId,
    same_language: Annotated[bool, Field(description="Only suggest books in the same language as this one.")] = True,
) -> dict:
    """'What should I read next?' Free public-domain books similar to this one, plus books other
    readers saved alongside it. Paid RapidAPI plans get longer lists."""
    return await _call(ctx, BOOKS_HOST, "GET", f"/recommend/{book_id}", {"same_language": same_language})


# Free Paper Finder

@mcp.tool(title="Search free research papers", annotations=READ_ONLY)
async def search_papers(
    ctx: Context,
    query: Annotated[str, Field(description="Topic, title or DOI, such as 'sleep and memory' or '10.1126/science.abi8370'. Can be empty if author is given.")] = "",
    author: Annotated[str | None, Field(description="Author name, such as 'Jan Born'.")] = None,
    year_from: Annotated[int | None, Field(ge=1500, le=2100, description="Only papers published in or after this year.")] = None,
    year_to: Annotated[int | None, Field(ge=1500, le=2100, description="Only papers published in or before this year.")] = None,
    limit: Annotated[int, Field(ge=1, le=30, description="How many results to return, 1 to 30.")] = 9,
) -> dict:
    """Find research papers you can read for free, legally, from OpenAlex (every subject) and
    Europe PMC (health and life sciences). Each result has read_url, pdf_url when there is one,
    and free_copy (where the free copy lives, which version and its license). Retracted papers
    and shadow libraries are never returned."""
    return await _call(ctx, BOOKS_HOST, "GET", "/papers/search", {
        "q": query, "author": author, "year_from": year_from, "year_to": year_to,
        "limit": max(1, min(limit, 30)),
    })


@mcp.tool(title="Check one paper for a free copy", annotations=READ_ONLY)
async def check_paper(
    ctx: Context,
    doi: Annotated[str, Field(description="The paper's DOI, such as 10.1126/science.abi8370. A doi.org link works too.")],
) -> dict:
    """Is there a free, legal copy of this exact paper? free is true with its links when there
    is one; when there isn't, the answer suggests a library or emailing the authors."""
    doi = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", doi.strip(), flags=re.I)
    return await _call(ctx, BOOKS_HOST, "GET", f"/papers/doi/{quote(doi, safe='/')}")


# Clean PDF Reader

@mcp.tool(title="Read a PDF", annotations=READ_ONLY)
async def read_pdf(
    ctx: Context,
    url: PdfUrl,
    page: Annotated[int, Field(ge=1, description="Reading page to return, starting at 1 (pages are split by word count, not the PDF's own pages).")] = 1,
    words_per_page: Annotated[int, Field(ge=100, le=5000, description="About how many words each reading page holds, 100 to 5000.")] = 900,
) -> dict:
    """Read a PDF from a public link as clean text, page by page, with headers, footers and
    broken line endings fixed."""
    return await _call(ctx, PDF_HOST, "GET", "/pdf/read", {
        "url": url, "page": max(1, page), "words_per_page": max(100, min(words_per_page, 5000)),
    })


@mcp.tool(title="PDF chapters", annotations=READ_ONLY)
async def pdf_chapters(
    ctx: Context,
    url: PdfUrl,
    chapter: Annotated[int | None, Field(ge=1, description="Chapter number to return the full text of. Leave out to get just the chapter list.")] = None,
) -> dict:
    """List a PDF's chapters, or get the full text of one chapter."""
    return await _call(ctx, PDF_HOST, "GET", "/pdf/chapters", {"url": url, "chapter": chapter})


@mcp.tool(title="PDF details and tables", annotations=READ_ONLY)
async def pdf_info(
    ctx: Context,
    url: PdfUrl,
    tables: Annotated[bool, Field(description="Also find and return the tables in the PDF.")] = True,
) -> dict:
    """A PDF's details (title, author, page count, dates) and any tables found in it."""
    return await _call(ctx, PDF_HOST, "GET", "/pdf/info", {"url": url, "tables": tables})


# Doc Summarizer

@mcp.tool(title="Summarize text", annotations=READ_ONLY)
async def summarize_text(
    ctx: Context,
    text: Annotated[str, Field(description="The text to summarize, up to 500,000 characters. Markdown headings and 'Chapter 1' lines become sections.")],
    length: Length = "medium",
    title: Annotated[str | None, Field(description="Optional title for the text.")] = None,
    mode: Mode = "extractive",
) -> dict:
    """Summarize text: returns a summary, key points, keywords and a summary of each section."""
    return await _call(ctx, SUMMARIZER_HOST, "POST", "/summarize/text",
                       body={"text": text, "length": length, "title": title, "mode": mode})


@mcp.tool(title="Summarize a web page or PDF link", annotations=READ_ONLY)
async def summarize_url(
    ctx: Context,
    url: Annotated[str, Field(description="Public link to a web page (article, blog post, docs) or a PDF, starting with https://.")],
    length: Length = "medium",
    mode: Mode = "extractive",
) -> dict:
    """Summarize a web page or a PDF link: returns a summary, key points, keywords and a
    summary of each section."""
    return await _call(ctx, SUMMARIZER_HOST, "GET", "/summarize/url",
                       {"url": url, "length": length, "mode": mode})


usage_log.install_mcp(mcp, api_key, NOT_SUBSCRIBED, PLAN_LIMIT, SIGNUP_HELP)


def build_app():
    """The ASGI app served at /mcp. Its session manager must be run by the main app's lifespan."""
    return mcp.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
