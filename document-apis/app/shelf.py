"""The shelf: each RapidAPI user's own saved book lists.

Who's calling comes from the X-RapidAPI-User header and their plan from
X-RapidAPI-Subscription, both added by RapidAPI on every request (callers can't
fake them, because the proxy-secret guard only lets RapidAPI traffic in).
"""
import asyncio
import json

from fastapi import APIRouter, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from . import shelf_store as db

router = APIRouter(prefix="/shelf", tags=["Shelf (saved lists)"])

STATUSES = ("want_to_read", "reading", "finished")
DEFAULT_LIST = "My Shelf"

# plan -> (max lists, max saved books)
LIMITS = {
    "BASIC": (3, 30),
    "PRO": (9, 300),
    "ULTRA": (99, 9999),
    "MEGA": (99, 9999),
}


class NewList(BaseModel):
    name: str = Field(..., min_length=1, max_length=60, examples=["Summer reading"])


class SaveBook(BaseModel):
    book_id: str = Field(..., max_length=80, examples=["gutenberg:216"])
    list_id: str | None = Field(None, max_length=40, description="Leave out to save to 'My Shelf'")
    status: str = Field("want_to_read", pattern="^(want_to_read|reading|finished)$")
    notes: str | None = Field(None, max_length=2000)


class UpdateBook(BaseModel):
    status: str | None = Field(None, pattern="^(want_to_read|reading|finished)$")
    notes: str | None = Field(None, max_length=2000)
    page: int | None = Field(None, ge=1, le=100000, description="Where you left off in /read")
    list_id: str | None = Field(None, max_length=40, description="Move the book to another of your lists")


# ---------- helpers ----------

def _store() -> db.Store:
    try:
        s = db.get_store()
    except db.StoreUnavailable:
        raise HTTPException(503, "Saved lists are having trouble reaching their database. Please try again in a few minutes.")
    if s is None:
        raise HTTPException(503, "Saved lists aren't switched on for this server yet.")
    return s


def _who(user: str | None) -> str:
    user = (user or "").strip()
    if not user:
        raise HTTPException(401, "Saved lists need a RapidAPI account. Call this API through RapidAPI.")
    return user[:120]


def _limits(plan: str | None) -> tuple[str, int, int]:
    p = (plan or "BASIC").strip().upper()
    lists, books = LIMITS.get(p, LIMITS["BASIC"])
    return (p if p in LIMITS else "BASIC"), lists, books


async def _q(sql: str, params: tuple = (), fetch: str | None = None):
    return await asyncio.to_thread(_store().execute, sql, params, fetch)


async def _count(table: str, user: str) -> int:
    row = await _q(f"SELECT COUNT(*) AS n FROM {table} WHERE user_id = %s", (user,), "one")
    return int(row["n"])


async def _own_list(user: str, list_id: str) -> dict:
    row = await _q("SELECT id, name, created_at FROM bookshelf_lists WHERE id = %s AND user_id = %s",
                   (list_id, user), "one")
    if not row:
        raise HTTPException(404, "You don't have a list with that id.")
    return row


async def _own_item(user: str, item_id: str) -> dict:
    row = await _q(f"SELECT {db.ITEM_COLS} FROM bookshelf_items WHERE id = %s AND user_id = %s",
                   (item_id, user), "one")
    if not row:
        raise HTTPException(404, "You don't have a saved book with that id.")
    return row


async def _create_list(user: str, name: str, plan: str | None) -> dict:
    _, max_lists, _ = _limits(plan)
    name = " ".join(name.split())
    if await _count("bookshelf_lists", user) >= max_lists:
        raise HTTPException(403, f"Your plan allows {max_lists} lists. Upgrade for more.")
    exists = await _q("SELECT id FROM bookshelf_lists WHERE user_id = %s AND LOWER(name) = LOWER(%s)",
                      (user, name), "one")
    if exists:
        raise HTTPException(409, f"You already have a list called '{name}'.")
    row = {"id": db.new_id(), "name": name, "created_at": db.now()}
    await _q("INSERT INTO bookshelf_lists (id, user_id, name, created_at, updated_at) VALUES (%s, %s, %s, %s, %s)",
             (row["id"], user, name, row["created_at"], row["created_at"]))
    return row


# ---------- endpoints ----------

@router.get("")
async def shelf_overview(
    x_rapidapi_user: str | None = Header(None),
    x_rapidapi_subscription: str | None = Header(None),
):
    """Your lists, how many books are in each, and what your plan allows."""
    user = _who(x_rapidapi_user)
    plan, max_lists, max_books = _limits(x_rapidapi_subscription)
    lists = await _q(
        "SELECT l.id, l.name, l.created_at, COUNT(i.id) AS book_count "
        "FROM bookshelf_lists l LEFT JOIN bookshelf_items i ON i.list_id = l.id "
        "WHERE l.user_id = %s GROUP BY l.id, l.name, l.created_at ORDER BY l.created_at",
        (user,), "all")
    by_status = await _q("SELECT status, COUNT(*) AS n FROM bookshelf_items WHERE user_id = %s GROUP BY status",
                         (user,), "all")
    counts = {s: 0 for s in STATUSES}
    counts.update({r["status"]: int(r["n"]) for r in by_status})
    for l in lists:
        l["book_count"] = int(l["book_count"])
    return {
        "plan": plan,
        "limits": {"lists": max_lists, "books": max_books},
        "used": {"lists": len(lists), "books": sum(counts.values())},
        "by_status": counts,
        "lists": lists,
    }


@router.post("/lists", status_code=201)
async def create_list(
    body: NewList,
    x_rapidapi_user: str | None = Header(None),
    x_rapidapi_subscription: str | None = Header(None),
):
    """Make a new list, like 'Summer reading' or 'Audiobooks for the drive'."""
    return await _create_list(_who(x_rapidapi_user), body.name, x_rapidapi_subscription)


@router.get("/lists/{list_id}")
async def get_list(
    list_id: str,
    status: str | None = Query(None, pattern="^(want_to_read|reading|finished)$"),
    x_rapidapi_user: str | None = Header(None),
):
    """One list and the books saved in it (optionally only one status)."""
    user = _who(x_rapidapi_user)
    lst = await _own_list(user, list_id)
    sql = f"SELECT {db.ITEM_COLS} FROM bookshelf_items WHERE list_id = %s AND user_id = %s"
    params: tuple = (list_id, user)
    if status:
        sql += " AND status = %s"
        params += (status,)
    rows = await _q(sql + " ORDER BY added_at DESC", params, "all")
    return {**lst, "count": len(rows), "books": [db.item_out(r) for r in rows]}


@router.patch("/lists/{list_id}")
async def rename_list(list_id: str, body: NewList, x_rapidapi_user: str | None = Header(None)):
    """Rename a list."""
    user = _who(x_rapidapi_user)
    await _own_list(user, list_id)
    name = " ".join(body.name.split())
    clash = await _q("SELECT id FROM bookshelf_lists WHERE user_id = %s AND LOWER(name) = LOWER(%s) AND id <> %s",
                     (user, name, list_id), "one")
    if clash:
        raise HTTPException(409, f"You already have a list called '{name}'.")
    await _q("UPDATE bookshelf_lists SET name = %s, updated_at = %s WHERE id = %s AND user_id = %s",
             (name, db.now(), list_id, user))
    return await _own_list(user, list_id)


@router.delete("/lists/{list_id}", status_code=204)
async def delete_list(list_id: str, x_rapidapi_user: str | None = Header(None)):
    """Delete a list and every book saved in it."""
    user = _who(x_rapidapi_user)
    await _own_list(user, list_id)
    await _q("DELETE FROM bookshelf_items WHERE list_id = %s AND user_id = %s", (list_id, user))
    await _q("DELETE FROM bookshelf_lists WHERE id = %s AND user_id = %s", (list_id, user))
    return Response(status_code=204)


@router.post("/books", status_code=201)
async def save_book(
    body: SaveBook,
    x_rapidapi_user: str | None = Header(None),
    x_rapidapi_subscription: str | None = Header(None),
):
    """Save a book from /search to one of your lists (or to 'My Shelf')."""
    from .main import _lookup, _split_id  # here to avoid a circular import

    user = _who(x_rapidapi_user)
    _, _, max_books = _limits(x_rapidapi_subscription)
    if await _count("bookshelf_items", user) >= max_books:
        raise HTTPException(403, f"Your plan allows {max_books} saved books. Upgrade for more.")

    if body.list_id:
        list_id = (await _own_list(user, body.list_id))["id"]
    else:
        row = await _q("SELECT id FROM bookshelf_lists WHERE user_id = %s AND name = %s",
                       (user, DEFAULT_LIST), "one")
        list_id = row["id"] if row else (await _create_list(user, DEFAULT_LIST, x_rapidapi_subscription))["id"]

    src, raw = _split_id(body.book_id.strip())
    book_id = f"{src}:{raw}"
    dupe = await _q("SELECT id FROM bookshelf_items WHERE list_id = %s AND book_id = %s", (list_id, book_id), "one")
    if dupe:
        raise HTTPException(409, f"That book is already in this list (saved id {dupe['id']}).")

    info = await _lookup(src, raw)  # also confirms it's a real, public-domain book
    stamp = db.now()
    item = {
        "id": db.new_id(), "list_id": list_id, "book_id": book_id,
        "title": info["title"],
        "authors": json.dumps([a["name"] for a in info["authors"]]),
        "source": info["source"], "kind": info["kind"], "cover": info.get("cover"),
        "read_online": info.get("read_online"),
        "status": body.status, "notes": body.notes, "page": None,
        "added_at": stamp, "updated_at": stamp,
    }
    cols = db.ITEM_COLS.split(", ")
    await _q(
        f"INSERT INTO bookshelf_items (user_id, {db.ITEM_COLS}) VALUES (%s, {', '.join(['%s'] * len(cols))})",
        (user, *[item[c] for c in cols]))
    return db.item_out(item)


@router.get("/books")
async def my_books(
    status: str | None = Query(None, pattern="^(want_to_read|reading|finished)$",
                               description="e.g. reading = everything you're in the middle of"),
    x_rapidapi_user: str | None = Header(None),
):
    """Every book you've saved, across all lists."""
    user = _who(x_rapidapi_user)
    sql = f"SELECT {db.ITEM_COLS} FROM bookshelf_items WHERE user_id = %s"
    params: tuple = (user,)
    if status:
        sql += " AND status = %s"
        params += (status,)
    rows = await _q(sql + " ORDER BY updated_at DESC", params, "all")
    return {"count": len(rows), "books": [db.item_out(r) for r in rows]}


@router.patch("/books/{item_id}")
async def update_book(item_id: str, body: UpdateBook, x_rapidapi_user: str | None = Header(None)):
    """Change a saved book's status, notes, page, or move it to another list."""
    user = _who(x_rapidapi_user)
    item = await _own_item(user, item_id)
    changes = body.model_dump(exclude_unset=True)
    changes = {k: v for k, v in changes.items() if v is not None or k == "notes"}
    if not changes:
        raise HTTPException(400, "Send at least one of: status, notes, page, list_id.")
    if "list_id" in changes and changes["list_id"] != item["list_id"]:
        await _own_list(user, changes["list_id"])
        clash = await _q("SELECT id FROM bookshelf_items WHERE list_id = %s AND book_id = %s",
                         (changes["list_id"], item["book_id"]), "one")
        if clash:
            raise HTTPException(409, "That book is already in the list you're moving it to.")
    changes["updated_at"] = db.now()
    sets = ", ".join(f"{k} = %s" for k in changes)
    await _q(f"UPDATE bookshelf_items SET {sets} WHERE id = %s AND user_id = %s",
             (*changes.values(), item_id, user))
    return db.item_out(await _own_item(user, item_id))


@router.delete("/books/{item_id}", status_code=204)
async def remove_book(item_id: str, x_rapidapi_user: str | None = Header(None)):
    """Take a book off your shelf."""
    user = _who(x_rapidapi_user)
    await _own_item(user, item_id)
    await _q("DELETE FROM bookshelf_items WHERE id = %s AND user_id = %s", (item_id, user))
    return Response(status_code=204)
