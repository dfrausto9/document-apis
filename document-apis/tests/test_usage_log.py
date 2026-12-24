"""Usage log lines for REST requests that arrive through the RapidAPI proxy."""
import hashlib
import hmac
import json
import logging

import pytest
from fastapi.testclient import TestClient

from app import main

client = TestClient(main.app)
TEXT = ("These are my private words about the river. The river floods every spring and feeds the valley. "
        "Farmers plant maize after the water goes down. The harvest is shared between the three villages. "
        "Every autumn the children help to carry the dry ears home and store them for winter.")
PROXY = {"X-RapidAPI-Proxy-Secret": "s3cret", "X-RapidAPI-User": "dani", "X-RapidAPI-Subscription": "BASIC"}


@pytest.fixture
def logged(caplog, monkeypatch):
    monkeypatch.setattr(main, "PROXY_SECRET", "s3cret")
    monkeypatch.setenv("LOG_SALT", "pepper")
    caplog.set_level(logging.INFO)
    return lambda: [json.loads(r.getMessage().split(" ", 1)[1]) for r in caplog.records
                    if r.getMessage().startswith("tool_call ")]


def test_proxy_request_is_logged_under_the_matching_tool_name(logged):
    r = client.post("/summarize/text", json={"text": TEXT}, headers=PROXY)
    assert r.status_code == 200
    [line] = logged()
    assert isinstance(line.pop("ms"), int)
    assert line == {"event": "tool_call", "tool": "summarize_text", "ok": True, "error_kind": None,
                    "plan": "BASIC", "user": hmac.new(b"pepper", b"dani", hashlib.sha256).hexdigest()[:12],
                    "via": "rest"}


def test_errors_are_logged_without_the_path_or_query(logged):
    assert client.get("/book/my-private-words", headers=PROXY).status_code == 400
    [line] = logged()
    assert (line["tool"], line["ok"], line["error_kind"]) == ("get_book", False, "other")
    assert "private" not in json.dumps(line)


def test_endpoint_without_a_tool_uses_its_function_name(logged):
    client.get("/shelf", headers=PROXY)
    assert [line["tool"] for line in logged()] == ["shelf_overview"]


def test_429_is_a_plan_limit_and_custom_plans_are_unknown(logged, monkeypatch):
    from fastapi import HTTPException

    def limited(_book_id):
        raise HTTPException(429, "slow down")

    monkeypatch.setattr(main, "_split_id", limited)
    client.get("/book/gutenberg:1", headers={**PROXY, "X-RapidAPI-Subscription": "CUSTOM"})
    [line] = logged()
    assert (line["error_kind"], line["plan"]) == ("plan_limit", "unknown")


def test_a_crash_is_still_logged_once(logged, monkeypatch):
    def boom(_book_id):
        raise ValueError("my private words")

    monkeypatch.setattr(main, "_split_id", boom)
    with pytest.raises(ValueError):
        client.get("/book/gutenberg:1", headers=PROXY)
    [line] = logged()
    assert (line["ok"], line["error_kind"]) == (False, "other")


@pytest.mark.parametrize("path,headers", [
    ("/health", PROXY),                 # not an API call
    ("/nothing/my-private-words", PROXY),  # no such endpoint
    ("/book/x", {}),                    # direct, refused by the guard
    ("/book/x", {"X-RapidAPI-Proxy-Secret": "wrong"}),
])
def test_other_requests_are_not_logged(logged, path, headers):
    client.get(path, headers=headers)
    assert logged() == []
