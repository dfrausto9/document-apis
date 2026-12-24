"""A few free tries through the MCP server, so people can see the tools work before getting a key.

Only book search, paper search and short extractive summaries are free. Nothing here costs
money per use (AI summaries stay paid). These calls don't go through RapidAPI, so they are
limited per visitor per day, with a daily total for everyone as the backstop: the visitor is
told apart by network address, which some AI apps share between many people and which a
determined caller can fake. Counts are kept in memory and restart with the server.
"""
import os
import time

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool

from . import find_page, papers, summarizer

PER_DAY = int(os.getenv("FREE_PER_DAY", "3"))              # searches, and separately summaries
TOTAL_PER_DAY = int(os.getenv("FREE_TOTAL_PER_DAY", "300"))  # everyone together
MAX_TEXT_CHARS = 20_000

PATHS = {"/search": "searches", "/papers/search": "searches", "/summarize/text": "summaries"}

_day = {"date": "", "total": 0, "visitors": {}}


class NotFree(Exception):
    """This call needs a key. The message says why, or is empty for tools that are never free."""


def reset() -> None:
    _day.update(date="", total=0, visitors={})


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _take(visitor: str, kind: str) -> int:
    """Use up one free try and return how many the visitor has left today."""
    if _day["date"] != _today():
        reset()
        _day["date"] = _today()
    used = _day["visitors"].get((visitor, kind), 0)
    if used >= PER_DAY:
        raise NotFree(f"You've used today's {PER_DAY} free {kind}.")
    if _day["total"] >= TOTAL_PER_DAY:
        raise NotFree("Today's free tries are all used up.")
    _day["visitors"][(visitor, kind)] = used + 1
    _day["total"] += 1
    return PER_DAY - used - 1


async def _search(params: dict) -> dict:
    from .main import search  # here to avoid a circular import

    # Calling the function directly skips the web layer, so apply its length limits here.
    author = params.get("author")
    return await search(q=(params.get("q") or "")[:200], author=author[:120] if author else None,
                        language=(params.get("language") or "")[:20] or None, type=params.get("type") or "all",
                        source="all", limit=params.get("limit") or 9)


async def _papers(params: dict) -> dict:
    author = params.get("author")
    find_page._count_paper_search()  # shares the daily paper limit with the /find page
    return await papers.find((params.get("q") or "")[:300], author[:120] if author else None,
                             params.get("year_from"), params.get("year_to"), params.get("limit") or 9)


async def _summarize(body: dict) -> dict:
    sections = summarizer.sections_from_text(body["text"])
    result = await run_in_threadpool(
        summarizer.summarize_sections, sections, title=body.get("title"),
        sentences=summarizer._options("short", None), key_points=5, keywords=10, by_section=True)
    return {"source": {"type": "text"}, "mode": "extractive", **result}


async def serve(path: str, params: dict | None, body: dict | None, headers) -> tuple[dict, int]:
    """Answer an MCP tool call that came without a key. Returns (result, free tries left today)."""
    kind = PATHS.get(path)
    if not kind or PER_DAY <= 0:
        raise NotFree("")
    if body and len(body.get("text") or "") > MAX_TEXT_CHARS:
        raise NotFree(f"Free summaries take up to {MAX_TEXT_CHARS:,} characters.")
    visitor = (headers.get("x-forwarded-for") or "").split(",")[0].strip() or "unknown"
    left = _take(visitor, kind)
    if path == "/search":
        result = await _search(params or {})
    elif path == "/papers/search":
        result = await _papers(params or {})
    else:
        result = await _summarize(body or {})
    return result, left
