"""MCP server for the document APIs.

Lets AI apps (Claude, ChatGPT, Cursor and others) use the Public Domain Book Finder,
Clean PDF Reader and Doc Summarizer as tools.

Every tool call goes through RapidAPI with the caller's own RapidAPI key, so plans,
usage limits and billing work exactly like normal API traffic. People connect with:

    URL:    https://<your-render-app>.onrender.com/mcp
    Header: X-RapidAPI-Key: <their RapidAPI key>
"""
import os
from typing import Any, Literal

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

BOOKS_HOST = os.getenv("RAPIDAPI_HOST_BOOKS", "public-domain-book-finder.p.rapidapi.com")
PDF_HOST = os.getenv("RAPIDAPI_HOST_PDF", "clean-pdf-reader.p.rapidapi.com")
SUMMARIZER_HOST = os.getenv("RAPIDAPI_HOST_SUMMARIZER", "doc-summarizer.p.rapidapi.com")

SIGNUP_HELP = (
    "This tool needs a RapidAPI key. Subscribe to the API on RapidAPI (there is a free Basic plan), "
    "then add your key to this MCP server's connection settings."
)

mcp = MCPServer(
    name="Document APIs",
    title="Public Domain Books, PDF Reader and Summarizer",
    description="Find and read free public-domain books, read PDFs as clean text, and summarize documents.",
    instructions=(
        "Use search_books to find free, legal public-domain books and audiobooks, then get_book or "
        "read_book with the id it returns (like gutenberg:1342). Use recommend_books for 'what should I "
        "read next'. Use read_pdf, pdf_chapters and pdf_info for PDF links. Use summarize_text or "
        "summarize_url to summarize writing."
    ),
    version="1.0.0",
)


async def _call(ctx: Context, host: str, method: str, path: str,
                params: dict | None = None, body: dict | None = None) -> dict[str, Any]:
    headers = ctx.headers or {}
    # Accept the RapidAPI key under its own header name or the standard ones,
    # since some AI apps only allow common header names like X-API-Key or Authorization.
    auth = headers.get("authorization") or ""
    bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else None
    key = headers.get("x-rapidapi-key") or headers.get("x-api-key") or bearer
    if not key:
        raise ToolError(SIGNUP_HELP)
    clean_params = {k: v for k, v in (params or {}).items() if v is not None}
    try:
        async with httpx.AsyncClient(timeout=60) as http:
            r = await http.request(
                method, f"https://{host}{path}", params=clean_params, json=body,
                headers={"X-RapidAPI-Key": key, "X-RapidAPI-Host": host},
            )
    except httpx.HTTPError:
        raise ToolError("The API didn't answer just now. Please try again in a minute.")
    try:
        data = r.json()
    except ValueError:
        data = {"error": r.text[:500]}
    if r.status_code >= 400:
        if r.status_code in (401, 403) and "subscribed" in r.text.lower():
            raise ToolError(f"Your RapidAPI key isn't subscribed to this API yet. {SIGNUP_HELP}")
        if r.status_code == 429:
            raise ToolError("You've reached your plan's limit on RapidAPI. Upgrading your plan raises it.")
        detail = data.get("detail") or data.get("error") or data.get("message") or data
        raise ToolError(f"Error {r.status_code}: {detail}")
    return data


# Public Domain Book Finder

@mcp.tool()
async def search_books(
    ctx: Context,
    query: str = "",
    author: str | None = None,
    language: str | None = None,
    type: Literal["all", "text", "audio"] = "all",
    limit: int = 9,
) -> dict:
    """Search 3 free, legal libraries at once (Project Gutenberg, Open Library, LibriVox) for
    public-domain books and audiobooks. Give a title, topic or keywords as query, and/or an author.
    type: 'text' for books, 'audio' for audiobooks. Returns ids like gutenberg:1342 for the other tools."""
    return await _call(ctx, BOOKS_HOST, "GET", "/search", {
        "q": query, "author": author, "language": language, "type": type, "limit": max(1, min(limit, 30)),
    })


@mcp.tool()
async def get_book(ctx: Context, book_id: str) -> dict:
    """Details and every free format (text, epub, audio, read-online link) for one book.
    book_id comes from search_books, e.g. gutenberg:1342."""
    return await _call(ctx, BOOKS_HOST, "GET", f"/book/{book_id}")


@mcp.tool()
async def read_book(ctx: Context, book_id: str, page: int = 1, chapter: int | None = None,
                    words_per_page: int = 900) -> dict:
    """Read a Project Gutenberg book as clean, ad-free text, one page at a time.
    To start reading the story itself, pass chapter=1: it skips title pages, prefaces and
    illustration lists in one call. Returns the page text, the chapter list, total_pages and next_page."""
    return await _call(ctx, BOOKS_HOST, "GET", f"/read/{book_id}", {
        "page": max(1, page), "chapter": chapter,
        "words_per_page": max(200, min(words_per_page, 5000)), "format": "text",
    })


@mcp.tool()
async def recommend_books(ctx: Context, book_id: str, same_language: bool = True) -> dict:
    """'What should I read next?' Free public-domain books similar to this one, plus books other
    readers saved alongside it. Paid RapidAPI plans get longer lists."""
    return await _call(ctx, BOOKS_HOST, "GET", f"/recommend/{book_id}", {"same_language": same_language})


# Clean PDF Reader

@mcp.tool()
async def read_pdf(ctx: Context, url: str, page: int = 1, words_per_page: int = 900) -> dict:
    """Read a PDF from a public link as clean text, page by page, with headers, footers and
    broken line endings fixed."""
    return await _call(ctx, PDF_HOST, "GET", "/pdf/read", {
        "url": url, "page": max(1, page), "words_per_page": max(100, min(words_per_page, 5000)),
    })


@mcp.tool()
async def pdf_chapters(ctx: Context, url: str, chapter: int | None = None) -> dict:
    """List a PDF's chapters, or get the full text of one chapter (chapter = its number)."""
    return await _call(ctx, PDF_HOST, "GET", "/pdf/chapters", {"url": url, "chapter": chapter})


@mcp.tool()
async def pdf_info(ctx: Context, url: str, tables: bool = True) -> dict:
    """A PDF's details (title, author, page count, dates) and any tables found in it."""
    return await _call(ctx, PDF_HOST, "GET", "/pdf/info", {"url": url, "tables": tables})


# Doc Summarizer

@mcp.tool()
async def summarize_text(
    ctx: Context,
    text: str,
    length: Literal["short", "medium", "long"] = "medium",
    title: str | None = None,
) -> dict:
    """Summarize text: returns a summary, key points, keywords and a summary of each section."""
    return await _call(ctx, SUMMARIZER_HOST, "POST", "/summarize/text",
                       body={"text": text, "length": length, "title": title})


@mcp.tool()
async def summarize_url(
    ctx: Context,
    url: str,
    length: Literal["short", "medium", "long"] = "medium",
) -> dict:
    """Summarize a web page (article, blog post, docs) or a PDF link: returns a summary,
    key points, keywords and a summary of each section."""
    return await _call(ctx, SUMMARIZER_HOST, "GET", "/summarize/url", {"url": url, "length": length})


def build_app():
    """The ASGI app served at /mcp. Its session manager must be run by the main app's lifespan."""
    return mcp.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
