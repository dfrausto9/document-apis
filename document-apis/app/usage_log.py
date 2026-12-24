"""One log line per API use, so real use can be measured:

    tool_call {"event":"tool_call","tool":"search_books","ok":true,"error_kind":null,
               "plan":"BASIC","user":"3f9a1c0b7d2e","via":"mcp","ms":231}

All of it lives here: MCP tool calls are logged by an MCP server middleware, REST requests
that arrive through RapidAPI by log_rest(). Only fixed values go into the line, never the key,
the caller's text, URLs, file names or document contents.

An MCP tool call goes out through RapidAPI and comes back in as a REST request to this same
app. It carries a random one-off id so that request isn't counted a second time as "rest",
and so RapidAPI's plan and user headers on it can be used for the "mcp" line. This relies on
one server process, and on RapidAPI passing the id header through.
"""
import contextvars
import hashlib
import hmac
import json
import logging
import os
import secrets
import time

log = logging.getLogger("bookfinder.usage")

CALL_HEADER = "X-Mcp-Call-Id"
PLANS = {"BASIC", "PRO", "ULTRA", "MEGA"}

# REST route -> the MCP tool that does the same thing, so the two can be compared.
# Routes that aren't listed are logged under their function name.
TOOL_FOR_ROUTE = {
    "/search": "search_books",
    "/book/{book_id}": "get_book",
    "/read/{book_id}": "read_book",
    "/recommend/{book_id}": "recommend_books",
    "/papers/search": "search_papers",
    "/papers/doi/{doi:path}": "check_paper",
    "/pdf/read": "read_pdf",
    "/pdf/chapters": "pdf_chapters",
    "/pdf/info": "pdf_info",
    "/summarize/text": "summarize_text",
    "/summarize/url": "summarize_url",
}

_current: contextvars.ContextVar[dict | None] = contextvars.ContextVar("mcp_call", default=None)
_pending: dict[str, dict] = {}  # call id -> the MCP call still waiting on RapidAPI


def outgoing_headers() -> dict[str, str]:
    """Headers to add to the request an MCP tool sends to RapidAPI."""
    call = _current.get()
    return {CALL_HEADER: call["id"]} if call else {}


def saw_response(headers) -> None:
    """Take the plan from RapidAPI's response, if it says."""
    call = _current.get()
    if call and headers.get("X-RapidAPI-Subscription"):
        call["plan"] = _plan(headers.get("X-RapidAPI-Subscription"))


def mark_free() -> None:
    """This MCP call was answered from the free allowance, without a key."""
    call = _current.get()
    if call:
        call["free"] = True


def _plan(value: str | None) -> str:
    value = (value or "").strip().upper()
    return value if value in PLANS else "unknown"


def _write(tool: str, error_kind: str | None, plan: str, who: str | None, via: str, started: float,
           free: bool = False) -> None:
    line = {"event": "tool_call", "tool": tool, "ok": error_kind is None, "error_kind": error_kind, "plan": plan}
    salt = os.getenv("LOG_SALT")
    if salt and who:
        line["user"] = hmac.new(salt.encode(), who.encode(), hashlib.sha256).hexdigest()[:12]
    if free:
        line["free"] = True
    line |= {"via": via, "ms": round((time.perf_counter() - started) * 1000)}
    log.info("tool_call %s", json.dumps(line, separators=(",", ":")))


async def log_rest(request, call_next):
    """Log a request that arrived through RapidAPI."""
    call = _pending.get(request.headers.get(CALL_HEADER, ""))
    if call:  # it's our own MCP tool call coming back: note who it is, and let the MCP side log it
        call["plan"] = _plan(request.headers.get("X-RapidAPI-Subscription"))
        call["user"] = request.headers.get("X-RapidAPI-User") or call["user"]
        return await call_next(request)

    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        route = request.scope.get("route")  # set by the router; no route means no such endpoint
        if route:
            _write(
                TOOL_FOR_ROUTE.get(route.path, route.name),
                None if status < 400 else "plan_limit" if status == 429 else "other",
                _plan(request.headers.get("X-RapidAPI-Subscription")),
                request.headers.get("X-RapidAPI-User") or request.headers.get("X-RapidAPI-Key"),
                "rest", started,
            )


def install_mcp(mcp, api_key, not_subscribed: str, plan_limit: str, no_key: str) -> None:
    """Log every tools/call on this MCP server, including ones rejected before the tool runs."""

    def error_kind(result: dict) -> str | None:
        if not result.get("isError"):
            return None
        text = " ".join(c.get("text", "") for c in result.get("content", []))
        # Order matters: the not-subscribed message also contains the no-key one.
        if not_subscribed in text:
            return "not_subscribed"
        if text.endswith(plan_limit):
            return "plan_limit"
        return "no_key" if text.endswith(no_key) else "other"

    async def middleware(ctx, call_next):
        if ctx.method != "tools/call" or ctx.request_id is None:
            return await call_next(ctx)
        started = time.perf_counter()
        key = api_key(ctx.request.headers) if ctx.request else None
        call = {"id": secrets.token_hex(16), "plan": "unknown" if key else "none", "user": key}
        name = (ctx.params or {}).get("name")
        # A made-up tool name is the caller's own text, so it isn't logged.
        tool = name if isinstance(name, str) and mcp._tool_manager.get_tool(name) else "unknown"
        kind = "other"
        _pending[call["id"]] = call
        token = _current.set(call)
        try:
            result = await call_next(ctx)
            kind = error_kind(result)
            return result
        finally:
            _current.reset(token)
            del _pending[call["id"]]
            _write(tool, kind, call["plan"], call["user"], "mcp", started, call.get("free", False))

    mcp.middleware.append(middleware)
