"""Recommendation endpoints, with a free teaser and more on paid plans.

| Plan  | Similar / Read next | Readers also saved | Save picks as a list |
|-------|---------------------|--------------------|----------------------|
| Basic | 3                   | locked (count shown) | locked             |
| Pro   | 6                   | yes                | yes                  |
| Ultra | 9                   | yes                | yes                  |
"""
import asyncio
import logging

from fastapi import APIRouter, Header, HTTPException, Query

from . import gutenberg, recommend, shelf_store as db, sources
from .shelf import _count, _limits, _q, _store, _who

log = logging.getLogger("bookfinder.recommend")
router = APIRouter(tags=["Recommendations"])

PICKS = {"BASIC": 3, "PRO": 6, "ULTRA": 9, "MEGA": 9}
PAID = {"PRO", "ULTRA", "MEGA"}
MIN_READERS = 3          # a "readers also saved" pairing needs at least this many different readers
REC_LIST = "Recommended for you"
MAX_RDF_CHECKS = 30      # public-domain checks per request, at most


def _plan(sub: str | None) -> str:
    return _limits(sub)[0]


CATALOG_BUSY = "Project Gutenberg isn't answering right now, so picks can't be checked. Please try again in a few minutes."


async def _public_domain_picks(ranked, want: int) -> list[tuple[int, float, list[str]]]:
    """Keep only titles Gutenberg confirms are public domain in the USA, checked a few at a time.
    Raises 503 when Gutenberg is down and nothing could be confirmed, instead of an empty list."""
    out, failed = [], 0
    async with sources.client() as http:
        for i in range(0, min(len(ranked), MAX_RDF_CHECKS), 6):
            batch = ranked[i:i + 6]
            checks = await asyncio.gather(*(gutenberg.is_public_domain(http, g) for g, _, _ in batch),
                                          return_exceptions=True)
            out += [r for r, ok in zip(batch, checks) if ok is True]
            failed += sum(1 for ok in checks if isinstance(ok, Exception))
            if len(out) >= want:
                break
    if not out and failed:
        log.warning("public-domain checks failed for %d candidates", failed)
        raise HTTPException(503, CATALOG_BUSY)
    return out[:want]


def _card(gid: int, score: float, shared: list[str], because: str | None = None) -> dict:
    b = gutenberg.to_result(gutenberg.get(gid))
    card = {
        "id": b["id"], "title": b["title"], "authors": [a["name"] for a in b["authors"]],
        "subjects": b["subjects"][:4], "cover": b["cover"], "read_online": b["read_online"],
        "clean_reader": b["clean_reader"], "why": recommend.explain(shared), "match": score,
    }
    if because:
        card["because_you_saved"] = because
    return card


async def _tags_for(book_id: str, offline: bool = False) -> tuple[set[str], int | None, str, str]:
    """(tags, gutenberg id or None, title, language) for any book id.
    offline: for Gutenberg books, use the catalog already in memory and skip the website."""
    from .main import _lookup, _split_id

    src, raw = _split_id(book_id)
    if offline and src == "gutenberg" and raw.isdigit():
        b = gutenberg.get(int(raw))
        if b:
            lang = sources.lang_code((b[2] or "en").split(";")[0]) or "en"
            return recommend.book_tags(b), int(raw), b[1], lang
    info = await _lookup(src, raw)
    lang = (info.get("languages") or ["en"])[0]
    lang = sources.lang_code(lang) or "en"
    if src == "gutenberg":
        b = gutenberg.get(int(raw))
        if b:
            return recommend.book_tags(b), int(raw), info["title"], lang
    return recommend.tags_from_info(info), None, info["title"], lang


async def _readers_also_saved(book_id: str, limit: int) -> list[dict]:
    """Books that 3+ different readers saved alongside this one. Anonymous counts only."""
    try:
        _store()
    except HTTPException:
        return []
    rows = await _q(
        "SELECT b.book_id, MAX(b.title) AS title, COUNT(DISTINCT b.user_id) AS readers "
        "FROM bookshelf_items a JOIN bookshelf_items b ON a.user_id = b.user_id AND b.book_id <> a.book_id "
        "WHERE a.book_id = %s GROUP BY b.book_id HAVING COUNT(DISTINCT b.user_id) >= %s "
        "ORDER BY readers DESC, MAX(b.title) LIMIT %s",
        (book_id, MIN_READERS, limit), "all")
    return [{"id": r["book_id"], "title": r["title"], "readers": int(r["readers"])} for r in rows]


def _upgrade_note(plan: str, hidden_picks: int, hidden_readers: int) -> dict | None:
    if plan in PAID and plan != "PRO":
        return None
    if plan == "PRO":
        return {"plan": "ULTRA", "message": "Ultra shows 9 picks per list."} if hidden_picks else None
    bits = []
    if hidden_picks:
        bits.append(f"{hidden_picks} more pick{'s' if hidden_picks != 1 else ''}")
    if hidden_readers:
        bits.append(f"{hidden_readers} reader pick{'s' if hidden_readers != 1 else ''}")
    if not bits:
        return None
    return {"plan": "PRO", "message": f"{' and '.join(bits)} waiting on Pro. Pro also saves picks as a list."}


@router.get("/recommend/{book_id}")
async def recommend_for_book(
    book_id: str,
    same_language: bool = Query(True, description="Only suggest books in this book's language"),
    x_rapidapi_subscription: str | None = Header(None),
):
    """Books like this one: similar books from the catalog, plus what other readers saved with it."""
    plan = _plan(x_rapidapi_subscription)
    want = PICKS[plan]
    await _ensure_catalog()
    tags, gid, title, lang = await _tags_for(book_id.strip())

    ranked = await asyncio.to_thread(
        recommend.similar, tags, {gid} if gid else set(), {recommend.norm_title(title)},
        lang if same_language else None, 40)
    picks = await _public_domain_picks(ranked, 9)  # find up to 9, show what the plan allows
    readers = await _readers_also_saved(book_id.strip(), 9)

    shown_readers = readers if plan in PAID else []
    body = {
        "book": {"id": book_id, "title": title},
        "plan": plan,
        "similar": [_card(*p) for p in picks[:want]],
        "readers_also_saved": shown_readers if plan in PAID else {"locked": True, "available": len(readers)},
        "audiobook": await _audiobook(title, tags),
    }
    note = _upgrade_note(plan, max(0, len(picks) - want), 0 if plan in PAID else len(readers))
    if note:
        body["upgrade"] = note
    return body


async def _audiobook(title: str, tags: set[str]) -> dict | None:
    """A LibriVox recording of the same title, if there is one."""
    try:
        async with sources.client() as http:
            found = await sources.search_librivox(http, title.split(":")[0][:80], None, None, 5)
    except Exception:
        return None
    want = recommend.norm_title(title)
    for b in found:
        if recommend.norm_title(b["title"]) == want:
            return {"id": b["id"], "title": b["title"], "listen": b["read_online"]}
    return None


async def _ensure_catalog():
    try:
        async with sources.client() as http:
            await gutenberg.load_catalog(http)
    except Exception as e:
        log.warning("catalog unavailable for recommendations: %s", e)
        raise HTTPException(503, "The book catalog didn't load just now. Please try again in a minute.")


@router.get("/shelf/recommendations")
async def read_next(
    save_as_list: bool = Query(False, description=f"Pro and Ultra: also save the picks as a '{REC_LIST}' list"),
    same_language: bool = Query(True, description="Only suggest books in the language of the saved book that led to each pick"),
    x_rapidapi_user: str | None = Header(None),
    x_rapidapi_subscription: str | None = Header(None),
):
    """Read next: picks based on the books on your shelf, skipping ones you already saved."""
    user = _who(x_rapidapi_user)
    plan = _plan(x_rapidapi_subscription)
    want = PICKS[plan]
    if save_as_list and plan not in PAID:
        raise HTTPException(403, "Saving picks as a list is on Pro and Ultra. Your 3 picks are still free without it.")

    rows = await _q(
        "SELECT book_id, title, status, updated_at FROM bookshelf_items WHERE user_id = %s "
        "ORDER BY updated_at DESC", (user,), "all")
    if not rows:
        return {"plan": plan, "picks": [], "message": "Save a book or two to your shelf first, then come back for picks."}
    await _ensure_catalog()

    saved_ids = {r["book_id"] for r in rows}
    saved_titles = {recommend.norm_title(r["title"]) for r in rows}
    seeds = rows[:12]  # the 12 most recently touched books
    totals: dict[int, list] = {}
    unreachable = 0
    for r in seeds:
        try:
            tags, gid, title, lang = await _tags_for(r["book_id"], offline=True)
        except HTTPException as e:
            unreachable += e.status_code == 503
            continue
        weight = 2.0 if r["status"] in ("reading", "finished") else 1.0
        for g, score, shared in await asyncio.to_thread(
                recommend.similar, tags, set(), saved_titles, lang if same_language else None, 25):
            if f"gutenberg:{g}" in saved_ids:
                continue
            cur = totals.setdefault(g, [0.0, shared, r["title"], 0.0])
            cur[0] += score * weight
            if score * weight > cur[3]:  # explain with the seed that matched best
                cur[1], cur[2], cur[3] = shared, r["title"], score * weight
    if not totals and unreachable:
        raise HTTPException(503, "The libraries your saved books come from aren't answering right now. Please try again in a few minutes.")
    ranked = sorted(((g, round(v[0], 2), v[1]) for g, v in totals.items()), key=lambda x: -x[1])
    picks = await _public_domain_picks(ranked, 9)
    because = {g: totals[g][2] for g, _, _ in picks}
    cards = [_card(g, s, sh, because[g]) for g, s, sh in picks[:want]]

    body = {"plan": plan, "based_on": len(seeds), "picks": cards}
    if save_as_list:
        body["saved_list"] = await _save_picks(user, plan, x_rapidapi_subscription, cards)
    note = _upgrade_note(plan, max(0, len(picks) - want), 0)
    if note:
        body["upgrade"] = note
    return body


async def _save_picks(user: str, plan: str, sub: str | None, cards: list[dict]) -> dict:
    """Put the picks into the 'Recommended for you' list, replacing what was there."""
    from .shelf import _create_list
    import json

    row = await _q("SELECT id FROM bookshelf_lists WHERE user_id = %s AND name = %s", (user, REC_LIST), "one")
    list_id = row["id"] if row else (await _create_list(user, REC_LIST, sub))["id"]
    await _q("DELETE FROM bookshelf_items WHERE list_id = %s AND user_id = %s", (list_id, user))
    room = _limits(sub)[2] - await _count("bookshelf_items", user)
    saved = 0
    for c in cards[:max(0, room)]:
        stamp = db.now()
        await _q(
            f"INSERT INTO bookshelf_items (user_id, {db.ITEM_COLS}) VALUES "
            f"(%s, {', '.join(['%s'] * len(db.ITEM_COLS.split(', ')))})",
            (user, db.new_id(), list_id, c["id"], c["title"], json.dumps(c["authors"]), "Project Gutenberg",
             "text", c["cover"], c["read_online"], "want_to_read", f"Recommended: {c['why']}", None, stamp, stamp))
        saved += 1
    return {"id": list_id, "name": REC_LIST, "saved": saved}
