"""Tests for the Doc Summarizer's AI mode. Run with: pytest tests/test_ai_summary.py"""

import json
import os
import sys

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import ai_summary, shelf_store, summarizer  # noqa: E402
from tests.test_summarizer import ARTICLE  # noqa: E402

app = FastAPI()
app.include_router(summarizer.router)
client = TestClient(app)

AI_REPLY = {
    "summary": "A small garden can support a honey bee hive if it is sunny, sheltered and planted with flowers.",
    "key_points": ["Langstroth hives are easiest to inspect.", "Leave bees enough honey for winter.",
                   "Lavender and clover feed the colony.", "Too many points get trimmed."],
}


def _model_answer(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.delenv("AI_BASIC_PER_MONTH", raising=False)
    shelf_store.set_store(shelf_store.Store("sqlite", ":memory:"))
    ai_summary.reset_for_tests()
    yield
    shelf_store.set_store(None)
    ai_summary.reset_for_tests()


def _ask(plan="PRO", user="dani", **extra):
    body = {"text": ARTICLE, "mode": "ai", "key_points": 3, **extra}
    return client.post("/summarize/text", json=body,
                       headers={"X-RapidAPI-Subscription": plan, "X-RapidAPI-User": user})


@respx.mock
def test_pro_gets_ai_summary_and_privacy_settings():
    route = respx.post(ai_summary.OPENROUTER_URL).mock(return_value=_model_answer(json.dumps(AI_REPLY)))
    r = _ask("PRO")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["mode"] == "ai" and j["ai"]["used"] is True
    assert j["summary"] == AI_REPLY["summary"]
    assert j["key_points"] == AI_REPLY["key_points"][:3]
    assert j["keywords"] and j["sections"]          # still filled in by the extractive summary
    sent = json.loads(route.calls[0].request.content)
    assert sent["provider"]["zdr"] is True and sent["provider"]["data_collection"] == "deny"
    assert sent["model"] == ai_summary.DEFAULT_MODEL
    assert "Honey bees can thrive" in sent["messages"][1]["content"]
    assert route.calls[0].request.headers["Authorization"] == "Bearer sk-or-test"


@respx.mock
def test_basic_gets_three_then_falls_back():
    route = respx.post(ai_summary.OPENROUTER_URL).mock(return_value=_model_answer(json.dumps(AI_REPLY)))
    lefts = [_ask("BASIC").json()["ai"]["free_left_this_month"] for _ in range(3)]
    assert lefts == [2, 1, 0]
    j = _ask("BASIC").json()
    assert j["mode"] == "extractive" and j["ai"]["used"] is False
    assert "Upgrade" in j["ai"]["note"]
    assert route.call_count == 3                     # the 4th never reached the model
    assert _ask("BASIC", user="someone-else").json()["mode"] == "ai"   # counted per user


@respx.mock
def test_failed_ai_call_does_not_use_up_a_basic_try():
    respx.post(ai_summary.OPENROUTER_URL).mock(return_value=httpx.Response(503, json={"error": "down"}))
    j = _ask("BASIC").json()
    assert j["mode"] == "extractive" and "unavailable" in j["ai"]["note"]
    assert ai_summary._used_this_month("dani") == 0


@respx.mock
def test_reply_wrapped_in_text_still_parses():
    wrapped = "Here you go:\n```json\n" + json.dumps(AI_REPLY) + "\n```"
    respx.post(ai_summary.OPENROUTER_URL).mock(return_value=_model_answer(wrapped))
    assert _ask("ULTRA").json()["summary"] == AI_REPLY["summary"]


@respx.mock
def test_unusable_reply_falls_back():
    respx.post(ai_summary.OPENROUTER_URL).mock(return_value=_model_answer("Sorry, I can't."))
    j = _ask("PRO").json()
    assert j["mode"] == "extractive" and "unusable" in j["ai"]["note"]
    assert j["summary"]                              # the extractive one is still there


def test_no_key_falls_back(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY")
    j = _ask("PRO").json()
    assert j["mode"] == "extractive" and "switched on" in j["ai"]["note"]


def test_basic_without_database_gets_extractive():
    shelf_store.set_store(None)
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("SHELF_SQLITE_PATH", None)
    j = _ask("BASIC").json()
    assert j["mode"] == "extractive" and "Pro and Ultra" in j["ai"]["note"]


def test_default_mode_is_extractive_and_never_calls_the_model():
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(ai_summary.OPENROUTER_URL)
        r = client.post("/summarize/text", json={"text": ARTICLE})
        assert r.json()["mode"] == "extractive" and "ai" not in r.json()
        assert route.call_count == 0


def test_bad_mode_is_rejected():
    r = client.post("/summarize/text", json={"text": ARTICLE, "mode": "magic"})
    assert r.status_code == 422


def test_long_documents_are_cut():
    sections = [{"title": "Big", "paragraphs": ["word " * 100_000]}]
    text, cut = ai_summary.document_text(sections, "Huge")
    assert cut and len(text) == ai_summary.AI_MAX_CHARS
