"""MCP server tests: RapidAPI is mocked, so nothing leaves the machine."""
import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import main, mcp_server
from app.main import app

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
KEY = {"X-RapidAPI-Key": "test-key"}


def rpc(client, method, params=None, headers=None, path="/mcp/"):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    r = client.post(path, json=body, headers={**HEADERS, **(headers or {})})
    assert r.status_code == 200, r.text
    return r.json()


def call(client, name, arguments, headers=KEY):
    return rpc(client, "tools/call", {"name": name, "arguments": arguments}, headers)["result"]


@pytest.fixture(scope="module")
def app_client():
    # The MCP session manager can only start once per process, so the app runs once for this file.
    old = main.PROXY_SECRET
    main.PROXY_SECRET = "secret-a,secret-b"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__regex=r"https://www\.gutenberg\.org/.*").mock(return_value=httpx.Response(503))
        with TestClient(app) as c:
            c.mock = mock
            yield c
    main.PROXY_SECRET = old


@pytest.fixture
def client(app_client):
    yield app_client
    app_client.mock.routes.clear()


def test_mcp_is_reachable_without_proxy_secret_but_api_is_not(client):
    assert client.get("/search?q=x").status_code == 403
    info = rpc(client, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    })
    assert info["result"]["serverInfo"]["name"] == "Document APIs"


def test_mcp_path_without_trailing_slash(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    headers=HEADERS, follow_redirects=False)
    assert r.status_code == 200
    assert "tools" in r.json()["result"]


def test_lists_all_eleven_tools(client):
    tools = {t["name"] for t in rpc(client, "tools/list")["result"]["tools"]}
    assert tools == {
        "search_books", "get_book", "read_book", "recommend_books", "search_papers", "check_paper",
        "read_pdf", "pdf_chapters", "pdf_info", "summarize_text", "summarize_url",
    }


def test_search_goes_through_rapidapi_with_callers_key(client):
    route = client.mock.get(f"https://{mcp_server.BOOKS_HOST}/search").mock(
        return_value=httpx.Response(200, json={"count": 1, "results": [{"id": "gutenberg:1342"}]}))
    result = call(client, "search_books", {"query": "pride and prejudice", "limit": 3})
    assert not result.get("isError")
    req = route.calls.last.request
    assert req.headers["X-RapidAPI-Key"] == "test-key"
    assert req.headers["X-RapidAPI-Host"] == mcp_server.BOOKS_HOST
    assert req.url.params["q"] == "pride and prejudice" and req.url.params["limit"] == "3"
    assert "author" not in req.url.params
    assert "gutenberg:1342" in json.dumps(result)


def test_summarize_text_posts_body(client):
    route = client.mock.post(f"https://{mcp_server.SUMMARIZER_HOST}/summarize/text").mock(
        return_value=httpx.Response(200, json={"summary": "Short."}))
    result = call(client, "summarize_text", {"text": "Some long text.", "length": "short"})
    assert not result.get("isError")
    assert json.loads(route.calls.last.request.content) == {"text": "Some long text.", "length": "short", "title": None, "mode": "extractive"}


def test_pdf_tool_uses_pdf_host(client):
    route = client.mock.get(f"https://{mcp_server.PDF_HOST}/pdf/chapters").mock(
        return_value=httpx.Response(200, json={"chapters": []}))
    call(client, "pdf_chapters", {"url": "https://example.com/a.pdf"})
    assert route.called
    assert "chapter" not in route.calls.last.request.url.params


def test_missing_key_explains_how_to_get_one(client):
    result = call(client, "search_books", {"query": "x"}, headers={})
    assert result["isError"]
    assert "RapidAPI key" in result["content"][0]["text"]


def test_rate_limit_message(client):
    client.mock.get(f"https://{mcp_server.BOOKS_HOST}/book/gutenberg:1").mock(
        return_value=httpx.Response(429, json={"message": "Too many requests"}))
    result = call(client, "get_book", {"book_id": "gutenberg:1"})
    assert result["isError"] and "limit" in result["content"][0]["text"]


@pytest.mark.parametrize("headers", [{"X-API-Key": "alt-key"}, {"Authorization": "Bearer alt-key"}])
def test_standard_header_names_work_too(client, headers):
    route = client.mock.get(f"https://{mcp_server.BOOKS_HOST}/book/gutenberg:2").mock(
        return_value=httpx.Response(200, json={"id": "gutenberg:2"}))
    result = call(client, "get_book", {"book_id": "gutenberg:2"}, headers=headers)
    assert not result.get("isError")
    assert route.calls.last.request.headers["X-RapidAPI-Key"] == "alt-key"


def test_read_book_passes_chapter(client):
    route = client.mock.get(f"https://{mcp_server.BOOKS_HOST}/read/gutenberg:1342").mock(
        return_value=httpx.Response(200, json={"page": 7}))
    call(client, "read_book", {"book_id": "gutenberg:1342", "chapter": 1})
    assert route.calls.last.request.url.params["chapter"] == "1"


def test_every_tool_is_read_only_and_every_option_is_described(client):
    tools = rpc(client, "tools/list")["result"]["tools"]
    assert len(tools) == 11
    for t in tools:
        ann = t.get("annotations") or {}
        assert ann.get("readOnlyHint") is True and ann.get("destructiveHint") is False, t["name"]
        assert t.get("title"), t["name"]
        for name, prop in t["inputSchema"]["properties"].items():
            assert prop.get("description"), f"{t['name']}.{name} has no description"


def test_icon_is_served_without_proxy_secret(client):
    r = client.get("/icon.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    info = rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "t", "version": "1"}})["result"]["serverInfo"]
    assert info["version"] == "1.3.0"
    assert info["icons"][0]["src"].endswith("/icon.png")


def test_search_papers_sends_filters_to_the_book_finder(client):
    route = client.mock.get(f"https://{mcp_server.BOOKS_HOST}/papers/search").mock(
        return_value=httpx.Response(200, json={"count": 1, "results": [{"title": "Sleep", "free": True}]}))
    result = call(client, "search_papers", {"query": "sleep and memory", "year_from": 2015, "limit": 3})
    assert not result.get("isError")
    params = route.calls.last.request.url.params
    assert params["q"] == "sleep and memory" and params["year_from"] == "2015" and params["limit"] == "3"
    assert "author" not in params and "year_to" not in params
    assert route.calls.last.request.headers["X-RapidAPI-Key"] == "test-key"


@pytest.mark.parametrize("given", ["10.1126/science.abi8370", "https://doi.org/10.1126/science.abi8370",
                                   "doi: 10.1126/science.abi8370"])
def test_check_paper_cleans_the_doi(client, given):
    route = client.mock.get(f"https://{mcp_server.BOOKS_HOST}/papers/doi/10.1126/science.abi8370").mock(
        return_value=httpx.Response(200, json={"free": True}))
    result = call(client, "check_paper", {"doi": given})
    assert not result.get("isError") and route.called
