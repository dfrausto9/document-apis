"""Book recommendations from the Project Gutenberg catalog.

Every Gutenberg book comes with its authors, its Library of Congress subjects
("Taoism", "Philosophy, Chinese") and Gutenberg's own bookshelves. Two books are
similar when they share these, and a shared tag counts more the rarer it is: sharing
"Taoism" (a few dozen books) says far more than sharing "Fiction" (thousands).
That's the classic TF-IDF idea, run over an in-memory index of the whole catalog.
"""
import math
import re
import sys
import threading
from collections import defaultdict

from . import gutenberg

AUTHOR_BOOST = 1.6     # the same author is a strong signal
CANDIDATE_MAX_DF = 4000  # tags on more books than this still score, but don't pull in candidates

_lock = threading.Lock()
_labels: dict[str, str] = {}  # tag -> readable name, e.g. "h:taoism" -> "Taoism"
_index: dict | None = None
_built_for = -1.0


def _fold(s: str) -> str:
    return " ".join(gutenberg._words(s))


def norm_title(t: str) -> str:
    t = _fold(re.split(r"[:;(\[]", t or "")[0])
    return re.sub(r"^(the|a|an) ", "", t)


def author_key(name: str) -> str:
    """'Austen, Jane' and 'Jane Austen' both become 'austen jane'."""
    words = [w for w in gutenberg._words(re.sub(r"\[[^\]]*\]|\d+|BCE", " ", name)) if len(w) > 1]
    return " ".join(sorted(words))


def _tags_from_subjects(subjects: list[str]) -> set[str]:
    tags = set()
    for s in subjects:
        s = s.strip()
        if not s:
            continue
        tags.add("s:" + _fold(s))
        head = s.split(" -- ")[0].strip()
        tag = "h:" + _fold(head)
        tags.add(tag)
        _labels.setdefault(tag, head)
    return tags


def book_tags(b: tuple) -> set[str]:
    gid, _, _, authors_raw, subjects_raw = b[:5]
    tags = set()
    for person in authors_raw.split(";"):
        if re.search(r"\[(?!author|creator)[^\]]*\]", person, re.I):
            continue  # skip translators, editors, illustrators
        k = author_key(person)
        if k:
            tags.add("a:" + k)
    tags |= _tags_from_subjects(subjects_raw.split(";"))
    shelves = b[8] if len(b) > 8 else ""
    for shelf in shelves.split(";"):
        shelf = re.sub(r"^(category|browsing):\s*", "", shelf.strip(), flags=re.I)
        if shelf:
            tag = "b:" + _fold(shelf)
            tags.add(tag)
            _labels.setdefault(tag, shelf)
    return {sys.intern(t) for t in tags}  # one shared copy of each tag string


def tags_from_info(info: dict) -> set[str]:
    """Tags for a book from another library (Open Library, LibriVox), from its details."""
    tags = {"a:" + k for a in info.get("authors", []) if (k := author_key(a.get("name") or ""))}
    return tags | _tags_from_subjects(info.get("subjects") or [])


def _build() -> dict:
    books = gutenberg.all_books()
    tags_of: dict[int, set[str]] = {}
    postings: dict[str, list[int]] = defaultdict(list)
    for b in books:
        t = book_tags(b)
        tags_of[b[0]] = t
        for tag in t:
            postings[tag].append(b[0])
    n = max(len(books), 1)
    idf = {tag: math.log(n / len(ids)) for tag, ids in postings.items()}
    return {"tags": tags_of, "postings": postings, "idf": idf,
            "title": {b[0]: norm_title(b[1]) for b in books},
            "lang": {b[0]: b[2] for b in books}}


def index() -> dict:
    """The index, rebuilt whenever the Gutenberg catalog has been refreshed."""
    global _index, _built_for
    stamp = gutenberg.loaded_at()
    if _index is None or _built_for != stamp:
        with _lock:
            if _index is None or _built_for != stamp:
                _index, _built_for = _build(), stamp
    return _index


def _weight(ix: dict, tag: str) -> float:
    w = ix["idf"].get(tag, 0.0)
    return w * AUTHOR_BOOST if tag.startswith("a:") else w


def similar(tags: set[str], exclude_ids: set[int] = frozenset(), exclude_titles: set[str] = frozenset(),
            language: str | None = None, limit: int = 30) -> list[tuple[int, float, list[str]]]:
    """Best Gutenberg matches for a set of tags: [(gid, score, shared_tags)], best first.
    One result per title, so 6 translations of the same book don't crowd the list."""
    ix = index()
    tags = {t for t in tags if t in ix["postings"]}
    scores: dict[int, float] = defaultdict(float)
    for tag in tags:
        ids = ix["postings"][tag]
        if len(ids) > CANDIDATE_MAX_DF:
            continue
        w = _weight(ix, tag)
        for gid in ids:
            scores[gid] += w
    # broad tags add a little to books already in the running
    for tag in tags:
        if len(ix["postings"][tag]) > CANDIDATE_MAX_DF:
            w = _weight(ix, tag)
            for gid in scores:
                if tag in ix["tags"][gid]:
                    scores[gid] += w
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    out, seen = [], set(exclude_titles)
    for gid, score in ranked:
        if gid in exclude_ids:
            continue
        if language and language not in ix["lang"].get(gid, "").split(";"):
            continue
        t = ix["title"].get(gid, "")
        if t in seen:
            continue
        seen.add(t)
        shared = sorted(tags & ix["tags"][gid], key=lambda x: -_weight(ix, x))
        out.append((gid, round(score, 2), shared))
        if len(out) >= limit:
            break
    return out


def explain(shared: list[str]) -> str:
    """'Same author; both about Taoism' from the shared tags."""
    parts = []
    if any(t.startswith("a:") for t in shared):
        parts.append("same author")
    topics = []
    for t in shared:
        if t[:2] in ("h:", "b:"):
            label = _labels.get(t, t[2:])
            if label not in topics:
                topics.append(label)
    if topics:
        parts.append("both about " + ", ".join(topics[:2]))
    text = "; ".join(parts) or "similar topics"
    return text[0].upper() + text[1:]
