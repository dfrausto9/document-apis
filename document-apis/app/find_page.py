"""The free public search page at /find, for readers who don't use APIs.

It has its own small search endpoint that works without RapidAPI, so it is limited:
9 results a search, a per-visitor limit each minute, and a daily limit on paper searches
that leaves part of the OpenAlex allowance for API customers.
"""
import os
import time
from collections import OrderedDict

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from . import papers

router = APIRouter(include_in_schema=False)
PAGE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "find.html")
PATHS = {"/find", "/find/search"}
RESULTS = 9
PER_MINUTE = int(os.getenv("FIND_PER_MINUTE", "12"))
PAPERS_PER_DAY = int(os.getenv("FIND_PAPERS_PER_DAY", "600"))

_visits: "OrderedDict[tuple[str, int], int]" = OrderedDict()
_day = {"date": "", "papers": 0}


def reset():
    _visits.clear()
    _day.update(date="", papers=0)


def _allow(visitor: str) -> None:
    slot = (visitor, int(time.time() // 60))
    _visits[slot] = _visits.get(slot, 0) + 1
    while len(_visits) > 5000:
        _visits.popitem(last=False)
    if _visits[slot] > PER_MINUTE:
        raise HTTPException(429, "That's a lot of searches at once. Please wait a minute and try again.")


def _count_paper_search() -> None:
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if _day["date"] != today:
        _day.update(date=today, papers=0)
    if _day["papers"] >= PAPERS_PER_DAY:
        raise HTTPException(429, "Paper search has reached its free limit for today. Books still work, and papers are back tomorrow.")
    _day["papers"] += 1


@router.get("/find")
async def find_page():
    return FileResponse(PAGE, media_type="text/html")


@router.get("/find/search")
async def find_search(request: Request, kind: str = Query("papers", pattern="^(papers|books)$"),
                      q: str = Query(..., min_length=2, max_length=200)):
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    _allow(forwarded or (request.client.host if request.client else "unknown"))
    if kind == "papers":
        _count_paper_search()
        return await papers.find(q, limit=RESULTS)
    from .main import search
    return await search(q=q, author=None, language=None, type="all", source="all", limit=RESULTS)
