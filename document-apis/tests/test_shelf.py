"""Saved lists ("the shelf"), tested on an in-memory SQLite database."""
import pytest
import respx
from fastapi.testclient import TestClient

from app import main, shelf_store
from app.main import app
from tests.test_api import mock_all, mock_pg

client = TestClient(app)
DANI = {"X-RapidAPI-User": "dani", "X-RapidAPI-Subscription": "BASIC"}
SAM = {"X-RapidAPI-User": "sam", "X-RapidAPI-Subscription": "PRO"}


@pytest.fixture(autouse=True)
def fresh_db():
    shelf_store.set_store(shelf_store.Store("sqlite", ":memory:"))
    main.book_cache.clear()
    yield
    shelf_store.set_store(None)


def test_needs_a_rapidapi_user():
    assert client.get("/shelf").status_code == 401


def test_off_without_database():
    shelf_store.set_store(None)
    assert client.get("/shelf", headers=DANI).status_code == 503


def test_empty_shelf_shows_plan():
    j = client.get("/shelf", headers=DANI).json()
    assert j["plan"] == "BASIC" and j["limits"] == {"lists": 3, "books": 30}
    assert j["lists"] == [] and j["used"] == {"lists": 0, "books": 0}


@respx.mock
def test_save_goes_to_my_shelf_and_snapshots_book():
    mock_pg(respx)
    r = client.post("/shelf/books", json={"book_id": "gutenberg:101"}, headers=DANI)
    assert r.status_code == 201, r.text
    item = r.json()
    assert item["title"] == "The Sample Way" and item["authors"] == ["Writer, Old"]
    assert item["status"] == "want_to_read" and item["source"] == "Project Gutenberg"
    shelf = client.get("/shelf", headers=DANI).json()
    assert [l["name"] for l in shelf["lists"]] == ["My Shelf"]
    assert shelf["lists"][0]["book_count"] == 1 and shelf["by_status"]["want_to_read"] == 1
    # same book twice in one list is refused
    assert client.post("/shelf/books", json={"book_id": "gutenberg:101"}, headers=DANI).status_code == 409


@respx.mock
def test_copyrighted_and_bad_ids_are_refused():
    mock_pg(respx)
    assert client.post("/shelf/books", json={"book_id": "gutenberg:102"}, headers=DANI).status_code == 451
    assert client.post("/shelf/books", json={"book_id": "nonsense"}, headers=DANI).status_code == 400
    assert client.get("/shelf", headers=DANI).json()["used"]["books"] == 0


@respx.mock
def test_lists_status_page_and_moving():
    mock_all(respx)
    lst = client.post("/shelf/lists", json={"name": "  Audiobooks  "}, headers=DANI).json()
    assert lst["name"] == "Audiobooks"
    assert client.post("/shelf/lists", json={"name": "audiobooks"}, headers=DANI).status_code == 409

    audio = client.post("/shelf/books", json={"book_id": "librivox:77", "list_id": lst["id"]}, headers=DANI).json()
    assert audio["kind"] == "audio"
    text = client.post("/shelf/books", json={"book_id": "gutenberg:101"}, headers=DANI).json()

    r = client.patch(f"/shelf/books/{text['id']}", json={"status": "reading", "page": 12, "notes": "good so far"},
                     headers=DANI)
    assert r.status_code == 200 and r.json()["page"] == 12 and r.json()["status"] == "reading"
    reading = client.get("/shelf/books", params={"status": "reading"}, headers=DANI).json()
    assert [b["id"] for b in reading["books"]] == [text["id"]]

    # move the text book into the Audiobooks list, then filter that list
    assert client.patch(f"/shelf/books/{text['id']}", json={"list_id": lst["id"]}, headers=DANI).status_code == 200
    got = client.get(f"/shelf/lists/{lst['id']}", headers=DANI).json()
    assert got["count"] == 2
    assert client.get(f"/shelf/lists/{lst['id']}", params={"status": "reading"}, headers=DANI).json()["count"] == 1

    assert client.patch(f"/shelf/lists/{lst['id']}", json={"name": "Listen + Read"}, headers=DANI).json()["name"] \
        == "Listen + Read"
    assert client.delete(f"/shelf/books/{audio['id']}", headers=DANI).status_code == 204
    assert client.delete(f"/shelf/lists/{lst['id']}", headers=DANI).status_code == 204
    assert client.get("/shelf/books", headers=DANI).json()["count"] == 0


@respx.mock
def test_users_cannot_see_each_others_shelves():
    mock_pg(respx)
    item = client.post("/shelf/books", json={"book_id": "gutenberg:101"}, headers=DANI).json()
    dani_list = client.get("/shelf", headers=DANI).json()["lists"][0]["id"]
    assert client.get("/shelf", headers=SAM).json()["lists"] == []
    assert client.get(f"/shelf/lists/{dani_list}", headers=SAM).status_code == 404
    assert client.patch(f"/shelf/books/{item['id']}", json={"status": "finished"}, headers=SAM).status_code == 404
    assert client.delete(f"/shelf/books/{item['id']}", headers=SAM).status_code == 404
    assert client.post("/shelf/books", json={"book_id": "gutenberg:101", "list_id": dani_list},
                       headers=SAM).status_code == 404


def test_plan_limits():
    for n in range(3):
        assert client.post("/shelf/lists", json={"name": f"List {n}"}, headers=DANI).status_code == 201
    r = client.post("/shelf/lists", json={"name": "One too many"}, headers=DANI)
    assert r.status_code == 403 and "3 lists" in r.json()["detail"]
    # a Pro user gets 9
    for n in range(9):
        assert client.post("/shelf/lists", json={"name": f"List {n}"}, headers=SAM).status_code == 201
    assert client.post("/shelf/lists", json={"name": "Ten"}, headers=SAM).status_code == 403


def test_unknown_plan_counts_as_basic():
    j = client.get("/shelf", headers={"X-RapidAPI-User": "x", "X-RapidAPI-Subscription": "weird"}).json()
    assert j["plan"] == "BASIC"


def test_bad_database_login_fails_fast_and_waits(monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError('FATAL:  password authentication failed for user "postgres"')

    shelf_store.set_store(None)
    monkeypatch.setattr(shelf_store, "_failed_at", 0.0)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:wrong@example.invalid/db")
    monkeypatch.setattr(shelf_store.Store, "__init__", boom)
    r = client.get("/shelf", headers=DANI)
    assert r.status_code == 503 and "database" in r.json()["detail"]
    assert client.get("/shelf", headers=DANI).status_code == 503
    assert len(calls) == 1  # no second login attempt during the wait
