"""Recommendations, on a small made-up catalog with realistic subjects and bookshelves."""
import gzip
import re

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import gutenberg, main, recommend, shelf_store
from app.main import app

client = TestClient(app)

ROWS = [
    (216, "Tao Te Ching", "Laozi", "Taoism; Philosophy, Chinese", "Category: Philosophy & Ethics"),
    (49965, "The Tao Teh King, or the Tao and Its Characteristics", "Laozi; Legge, James, 1815-1897 [Translator]",
     "Taoism; Philosophy, Chinese", "Category: Philosophy & Ethics"),
    (59709, "Chuang Tzu: Mystic, Moralist, and Social Reformer", "Zhuangzi", "Taoism; Philosophy, Chinese",
     "Category: Philosophy & Ethics"),
    (3330, "The Analects of Confucius", "Confucius", "Philosophy, Chinese; Confucianism",
     "Category: Philosophy & Ethics"),
    (7000, "Taoist Texts: Ethical, Political, and Speculative", "Balfour, Frederic Henry", "Taoism",
     "Category: Religion"),
    (999, "Modern Taoism Explained", "Writer, New, 1960-", "Taoism; Philosophy, Chinese",
     "Category: Philosophy & Ethics"),  # still under copyright: must never be recommended
    (1342, "Pride and Prejudice", "Austen, Jane, 1775-1817",
     "England -- Fiction; Love stories; Domestic fiction; Courtship -- Fiction", "Category: Novels"),
    (158, "Emma", "Austen, Jane, 1775-1817", "England -- Fiction; Domestic fiction; Young women -- Fiction",
     "Category: Novels"),
    (105, "Persuasion", "Austen, Jane, 1775-1817", "England -- Fiction; Love stories; Domestic fiction",
     "Category: Novels"),
    (2600, "War and Peace", "Tolstoy, Leo, graf, 1828-1910", "Napoleonic Wars, 1800-1815 -- Fiction; Russia -- Fiction",
     "Category: Novels"),
]
CATALOG = "Text#,Type,Issued,Title,Language,Authors,Subjects,LoCC,Bookshelves\n" + "".join(
    f'{g},Text,2001-01-01,"{t}",en,"{a}","{s}",B,"{b}"\n' for g, t, a, s, b in ROWS
) + '7337,Text,2001-01-01,"Tao Te King",fr,"Laozi","Taoism; Philosophy, Chinese",B,"Category: Philosophy & Ethics"\n' \
  + "".join(f'{5000+i},Text,2010-01-01,Filler {i},fr,"Nobody, A",Fiction,,\n' for i in range(1100))

PD = "<rdf><dcterms:rights>Public domain in the USA.</dcterms:rights></rdf>"
CR = "<rdf><dcterms:rights>Copyrighted.</dcterms:rights></rdf>"


def rdf(request):
    gid = int(re.search(r"/pg(\d+)\.rdf", str(request.url)).group(1))
    return httpx.Response(200, text=CR if gid == 999 else PD)


def mock_sources(router):
    router.get("https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz").mock(
        return_value=httpx.Response(200, content=gzip.compress(CATALOG.encode())))
    router.get(url__regex=r"https://www\.gutenberg\.org/cache/epub/\d+/pg\d+\.rdf").mock(side_effect=rdf)
    router.get("https://librivox.org/api/feed/audiobooks").mock(return_value=httpx.Response(404))


def plan(p, user="dani"):
    return {"X-RapidAPI-User": user, "X-RapidAPI-Subscription": p}


@pytest.fixture(autouse=True)
def fresh():
    main.search_cache.clear(); main.book_cache.clear(); main.text_cache.clear()
    gutenberg._books.clear(); gutenberg._by_id.clear(); gutenberg._rights.clear()
    gutenberg._loaded_at = 0
    shelf_store.set_store(shelf_store.Store("sqlite", ":memory:"))
    yield
    shelf_store.set_store(None)


@respx.mock
def test_similar_books_basic_teaser():
    mock_sources(respx)
    r = client.get("/recommend/gutenberg:216", headers=plan("BASIC"))
    assert r.status_code == 200, r.text
    j = r.json()
    ids = [b["id"] for b in j["similar"]]
    assert len(ids) == 3
    assert "gutenberg:999" not in ids and "gutenberg:216" not in ids  # copyrighted + itself
    assert ids[0] == "gutenberg:49965"  # same author and same subjects ranks first
    assert all(i in {"gutenberg:49965", "gutenberg:59709", "gutenberg:3330", "gutenberg:7000"} for i in ids)
    assert "1342" not in " ".join(ids)  # Austen has nothing to do with Taoism
    assert j["similar"][0]["why"].startswith("Same author")
    assert j["readers_also_saved"] == {"locked": True, "available": 0}
    assert j["upgrade"]["plan"] == "PRO" and "1 more pick" in j["upgrade"]["message"]


@respx.mock
def test_pro_sees_more_and_no_basic_teaser():
    mock_sources(respx)
    j = client.get("/recommend/gutenberg:216", headers=plan("PRO")).json()
    assert len(j["similar"]) == 4  # every public-domain match, up to 6
    assert j["readers_also_saved"] == []
    assert "upgrade" not in j


@respx.mock
def test_austen_gets_austen():
    mock_sources(respx)
    j = client.get("/recommend/gutenberg:1342", headers=plan("ULTRA")).json()
    ids = [b["id"] for b in j["similar"]]
    assert set(ids[:2]) == {"gutenberg:158", "gutenberg:105"}
    assert "gutenberg:216" not in ids


@respx.mock
def test_readers_also_saved_needs_three_readers():
    mock_sources(respx)
    for u in ("a", "b"):
        for book in ("gutenberg:216", "gutenberg:1342"):
            client.post("/shelf/books", json={"book_id": book}, headers=plan("PRO", u))
    j = client.get("/recommend/gutenberg:216", headers=plan("PRO")).json()
    assert j["readers_also_saved"] == []  # only 2 readers: too few to show, keeps shelves private
    for book in ("gutenberg:216", "gutenberg:1342"):
        client.post("/shelf/books", json={"book_id": book}, headers=plan("PRO", "c"))
    j = client.get("/recommend/gutenberg:216", headers=plan("PRO")).json()
    assert j["readers_also_saved"] == [{"id": "gutenberg:1342", "title": "Pride and Prejudice", "readers": 3}]
    basic = client.get("/recommend/gutenberg:216", headers=plan("BASIC")).json()
    assert basic["readers_also_saved"] == {"locked": True, "available": 1}
    assert "1 reader pick" in basic["upgrade"]["message"]


@respx.mock
def test_read_next_from_shelf():
    mock_sources(respx)
    assert client.get("/shelf/recommendations", headers=plan("BASIC")).json()["picks"] == []
    client.post("/shelf/books", json={"book_id": "gutenberg:1342", "status": "finished"}, headers=plan("BASIC"))
    j = client.get("/shelf/recommendations", headers=plan("BASIC")).json()
    ids = [p["id"] for p in j["picks"]]
    assert "gutenberg:1342" not in ids  # already on the shelf
    assert set(ids[:2]) == {"gutenberg:158", "gutenberg:105"}
    assert j["picks"][0]["because_you_saved"] == "Pride and Prejudice"
    assert len(ids) <= 3


@respx.mock
def test_read_next_same_language():
    mock_sources(respx)
    client.post("/shelf/books", json={"book_id": "gutenberg:216"}, headers=plan("PRO"))
    ids = [p["id"] for p in client.get("/shelf/recommendations", headers=plan("PRO")).json()["picks"]]
    assert ids and "gutenberg:7337" not in ids  # French edition left out by default
    j = client.get("/shelf/recommendations", params={"same_language": False}, headers=plan("PRO")).json()
    assert "gutenberg:7337" in [p["id"] for p in j["picks"]]


def gutenberg_down(router):
    """Catalog still loads, but every book page times out, like the Dec 6 outage."""
    router.get("https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz").mock(
        return_value=httpx.Response(200, content=gzip.compress(CATALOG.encode())))
    router.get(url__regex=r"https://www\.gutenberg\.org/cache/epub/\d+/pg\d+\.rdf").mock(
        return_value=httpx.Response(504))
    router.get("https://librivox.org/api/feed/audiobooks").mock(return_value=httpx.Response(404))


def test_read_next_says_so_when_gutenberg_is_down():
    with respx.mock:
        mock_sources(respx)
        client.post("/shelf/books", json={"book_id": "gutenberg:216"}, headers=plan("PRO"))
    gutenberg._rights.clear()
    with respx.mock:
        gutenberg_down(respx)
        r = client.get("/shelf/recommendations", headers=plan("PRO"))
    assert r.status_code == 503
    assert "try again" in r.json()["detail"]


def test_saved_rights_keep_picks_working_through_an_outage():
    with respx.mock:
        mock_sources(respx)
        client.post("/shelf/books", json={"book_id": "gutenberg:216"}, headers=plan("PRO"))
        before = client.get("/shelf/recommendations", headers=plan("PRO")).json()["picks"]
    assert before
    gutenberg._rights.clear()  # as after a restart: only the database remembers
    with respx.mock:
        gutenberg_down(respx)
        r = client.get("/shelf/recommendations", headers=plan("PRO"))
    assert r.status_code == 200, r.text
    assert [p["id"] for p in r.json()["picks"]] == [p["id"] for p in before]


def test_copyrighted_answers_are_rechecked_but_public_domain_is_kept():
    import time
    old = time.time() - 40 * 24 * 3600
    assert gutenberg._fresh(True, old)
    assert not gutenberg._fresh(False, old)
    assert gutenberg._fresh(False, time.time())


@respx.mock
def test_save_picks_as_list_is_paid():
    mock_sources(respx)
    client.post("/shelf/books", json={"book_id": "gutenberg:1342"}, headers=plan("BASIC"))
    r = client.get("/shelf/recommendations", params={"save_as_list": True}, headers=plan("BASIC"))
    assert r.status_code == 403 and "Pro" in r.json()["detail"]

    client.post("/shelf/books", json={"book_id": "gutenberg:216"}, headers=plan("PRO", "sam"))
    j = client.get("/shelf/recommendations", params={"save_as_list": True}, headers=plan("PRO", "sam")).json()
    saved = j["saved_list"]
    assert saved["name"] == "Recommended for you" and saved["saved"] == len(j["picks"]) > 0
    lst = client.get(f"/shelf/lists/{saved['id']}", headers=plan("PRO", "sam")).json()
    assert {b["book_id"] for b in lst["books"]} == {p["id"] for p in j["picks"]}
    assert lst["books"][0]["notes"].startswith("Recommended:")
    # running it again replaces the list instead of piling up
    again = client.get("/shelf/recommendations", params={"save_as_list": True}, headers=plan("PRO", "sam")).json()
    assert client.get(f"/shelf/lists/{again['saved_list']['id']}", headers=plan("PRO", "sam")).json()["count"] \
        == len(again["picks"])


def test_author_key_matches_both_name_orders():
    assert recommend.author_key("Austen, Jane, 1775-1817") == recommend.author_key("Jane Austen")
