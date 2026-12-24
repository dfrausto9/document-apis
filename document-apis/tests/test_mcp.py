"""MCP server tests: RapidAPI is mocked, so nothing leaves the machine."""
import hashlib
import hmac
import json
import logging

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


# ---------- usage logging ----------

TEXT = ("These are my private words about the river. The river floods every spring and feeds the valley. "
        "Farmers plant maize after the water goes down. The harvest is shared between the three villages. "
        "Every autumn the children help to carry the dry ears home and store them for winter.")
SECRET_BITS = ("test-key", "my private words", "example.com", "secret-file")


def tool_lines(caplog):
    return [json.loads(r.getMessage().split(" ", 1)[1]) for r in caplog.records
            if r.getMessage().startswith("tool_call ")]


@pytest.fixture
def logged(caplog, monkeypatch):
    monkeypatch.setenv("LOG_SALT", "pepper")
    caplog.set_level(logging.INFO)
    return lambda: tool_lines(caplog)


def hashed(value):
    return hmac.new(b"pepper", value.encode(), hashlib.sha256).hexdigest()[:12]


def through_rapidapi(client, host, user="dani", plan="PRO"):
    """Stand in for RapidAPI: add its headers and pass the request on to this same app."""
    async def forward(request):
        headers = {k: v for k, v in request.headers.items() if k not in ("host", "x-rapidapi-key")}
        headers |= {"X-RapidAPI-Proxy-Secret": "secret-a", "X-RapidAPI-User": user,
                    "X-RapidAPI-Subscription": plan}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://backend") as http:
            r = await http.request(request.method, request.url.raw_path.decode(),
                                   headers=headers, content=request.content)
        return httpx.Response(r.status_code, content=r.content, headers={"content-type": "application/json"})

    client.mock.route(host=host).mock(side_effect=forward)


def test_successful_call_logs_one_line_with_plan_and_user_from_rapidapi(client, logged, caplog):
    through_rapidapi(client, mcp_server.SUMMARIZER_HOST)
    result = call(client, "summarize_text", {"text": TEXT})
    assert not result.get("isError"), result
    [line] = logged()  # one line: the request that came back through RapidAPI isn't counted as rest
    assert list(line) == ["event", "tool", "ok", "error_kind", "plan", "user", "via", "ms"]
    assert isinstance(line.pop("ms"), int)
    assert line == {"event": "tool_call", "tool": "summarize_text", "ok": True, "error_kind": None,
                    "plan": "PRO", "user": hashed("dani"), "via": "mcp"}
    ours = [r.getMessage() for r in caplog.records if r.name == "bookfinder.usage"]
    assert not any(bit in m for m in ours for bit in SECRET_BITS)


def test_plan_can_come_from_the_response_header_and_user_from_the_key(client, logged):
    client.mock.get(f"https://{mcp_server.BOOKS_HOST}/book/gutenberg:5").mock(
        return_value=httpx.Response(200, json={}, headers={"X-RapidAPI-Subscription": "ultra"}))
    call(client, "get_book", {"book_id": "gutenberg:5"})
    [line] = logged()
    assert line["plan"] == "ULTRA" and line["user"] == hashed("test-key")


def test_missing_key_is_logged_as_no_key(client, logged):
    call(client, "search_books", {"query": "my private words"}, headers={})
    [line] = logged()
    assert (line["ok"], line["error_kind"], line["plan"]) == (False, "no_key", "none")
    assert "user" not in line


@pytest.mark.parametrize("status,body,kind", [
    (403, {"message": "You are not subscribed to this API."}, "not_subscribed"),
    (429, {"message": "Too many requests"}, "plan_limit"),
    (500, {"detail": "my private words secret-file"}, "other"),
])
def test_rapidapi_errors_are_classified(client, logged, status, body, kind):
    client.mock.get(f"https://{mcp_server.BOOKS_HOST}/book/gutenberg:6").mock(
        return_value=httpx.Response(status, json=body))
    call(client, "get_book", {"book_id": "gutenberg:6"})
    [line] = logged()
    assert (line["ok"], line["error_kind"], line["plan"]) == (False, kind, "unknown")


@pytest.mark.parametrize("params,tool", [
    ({"name": "read_pdf", "arguments": {"url": "https://example.com/secret-file.pdf", "page": 0}}, "read_pdf"),
    ({"name": "my private words", "arguments": {}}, "unknown"),
    ({"name": "get_book", "arguments": "my private words"}, "get_book"),
])
def test_calls_rejected_before_the_tool_runs_are_logged_too(client, logged, params, tool):
    rpc(client, "tools/call", params, KEY)
    [line] = logged()
    assert (line["tool"], line["ok"], line["error_kind"]) == (tool, False, "other")
    assert not any(bit in json.dumps(line) for bit in SECRET_BITS)


def test_without_log_salt_user_is_left_out(client, logged, monkeypatch):
    monkeypatch.delenv("LOG_SALT")
    call(client, "search_books", {"query": "x"}, headers={})
    client.mock.get(f"https://{mcp_server.BOOKS_HOST}/book/gutenberg:7").mock(
        return_value=httpx.Response(200, json={}))
    call(client, "get_book", {"book_id": "gutenberg:7"})
    assert len(logged()) == 2 and not any("user" in line for line in logged())


def test_listing_tools_is_not_logged(client, logged):
    rpc(client, "tools/list")
    assert logged() == []
