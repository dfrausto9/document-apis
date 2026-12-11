"""AI summaries for the Doc Summarizer (mode=ai).

The free extractive summary is always built first. When a caller asks for mode=ai, this
module asks an AI model (through OpenRouter) to write the summary and key points in its own
words, and swaps them into the response. Keywords and per-section summaries stay extractive.

Who gets it (from RapidAPI's X-RapidAPI-Subscription header):
    PRO, ULTRA, MEGA ... every AI request
    BASIC (free) ....... AI_BASIC_PER_MONTH requests a month (a teaser), then extractive

Privacy: requests only go to providers with zero data retention (provider.zdr), since
callers may send private documents.

If anything goes wrong (no key set, model down, odd reply), the caller still gets the free
extractive summary, with an "ai" block saying why it wasn't used. A Basic request only uses
up one of the month's tries when the AI summary actually succeeds.

Settings (environment variables):
    OPENROUTER_API_KEY   required for AI mode; without it every request falls back
    AI_SUMMARY_MODEL     default "z-ai/glm-5.3-flash"
    AI_BASIC_PER_MONTH   default 3
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone

import httpx
from fastapi import Request
from fastapi.concurrency import run_in_threadpool

from . import shelf_store

log = logging.getLogger("docsummarizer.ai")

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "z-ai/glm-5.3-flash"
AI_MAX_CHARS = 400_000          # about 100,000 tokens sent to the model, at most
AI_TIMEOUT = 90.0
FULL_ACCESS_PLANS = {"PRO", "ULTRA", "MEGA"}
SUMMARY_WORDS = {"short": 60, "medium": 120, "long": 250}

USAGE_SCHEMA = """CREATE TABLE IF NOT EXISTS ai_summary_usage (
    user_id TEXT NOT NULL,
    month TEXT NOT NULL,
    used INTEGER NOT NULL,
    PRIMARY KEY (user_id, month)
)"""

SYSTEM_PROMPT = (
    "You summarize documents accurately. Use only facts stated in the document; never add "
    "outside information or opinions. Write in the same language as the document. Reply with "
    "JSON only, no other text, in this exact shape: "
    '{"summary": "one paragraph", "key_points": ["point", "point"]}'
)


def _basic_limit() -> int:
    try:
        return max(0, int(os.getenv("AI_BASIC_PER_MONTH", "3")))
    except ValueError:
        return 3


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


# --------------------------------------------------------------------------
# Basic plan's monthly teaser
# --------------------------------------------------------------------------

_schema_ready = False


def _usage_store():
    """The shared database, or None if there isn't one or it can't be reached."""
    global _schema_ready
    try:
        store = shelf_store.get_store()
    except shelf_store.StoreUnavailable:
        return None
    if store is not None and not _schema_ready:
        store.execute(USAGE_SCHEMA)
        _schema_ready = True
    return store


def _used_this_month(user: str) -> int | None:
    """How many AI summaries this Basic user has had this month. None if we can't tell."""
    store = _usage_store()
    if store is None:
        return None
    row = store.execute("SELECT used FROM ai_summary_usage WHERE user_id = %s AND month = %s",
                        (user, _month()), "one")
    return int(row["used"]) if row else 0


def _count_one(user: str) -> None:
    store = _usage_store()
    if store is None:
        return
    store.execute(
        "INSERT INTO ai_summary_usage (user_id, month, used) VALUES (%s, %s, 1) "
        "ON CONFLICT (user_id, month) DO UPDATE SET used = ai_summary_usage.used + 1",
        (user, _month()))


def reset_for_tests() -> None:
    global _schema_ready
    _schema_ready = False


# --------------------------------------------------------------------------
# Talking to the model
# --------------------------------------------------------------------------

def document_text(sections: list[dict], title: str | None) -> tuple[str, bool]:
    """The document as plain text with its headings, cut to AI_MAX_CHARS. Returns (text, was_cut)."""
    parts = [f"Title: {title}"] if title else []
    for sec in sections:
        if sec.get("title"):
            parts.append(f"\n## {sec['title']}")
        parts.extend(sec["paragraphs"])
    text = "\n\n".join(parts)
    if len(text) <= AI_MAX_CHARS:
        return text, False
    return text[:AI_MAX_CHARS], True


def _parse_reply(content: str) -> dict | None:
    """Pull {"summary", "key_points"} out of the model's reply, even if it wrapped it in text."""
    if not content:
        return None
    match = re.search(r"\{.*\}", content, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    summary = data.get("summary")
    points = data.get("key_points") or []
    if not isinstance(summary, str) or not summary.strip() or not isinstance(points, list):
        return None
    return {"summary": summary.strip(),
            "key_points": [str(p).strip() for p in points if str(p).strip()]}


async def _ask_model(text: str, length: str, key_points: int) -> tuple[dict | None, str | None]:
    """Returns (result, None) on success or (None, reason) on failure."""
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return None, "AI summaries aren't switched on for this service yet."
    words = SUMMARY_WORDS.get(length, SUMMARY_WORDS["medium"])
    ask = (f"Summarize this document in one paragraph of about {words} words, then give "
           f"{key_points} key points that add detail the summary doesn't cover.\n\n"
           f"DOCUMENT:\n{text}")
    payload = {
        "model": os.getenv("AI_SUMMARY_MODEL", DEFAULT_MODEL),
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": ask}],
        "max_tokens": 4000,
        "reasoning": {"effort": "low"},
        # Private documents: only providers that keep nothing, cheapest first.
        "provider": {"zdr": True, "data_collection": "deny", "sort": "price"},
    }
    try:
        async with httpx.AsyncClient(timeout=AI_TIMEOUT) as http:
            r = await http.post(OPENROUTER_URL, json=payload,
                                headers={"Authorization": f"Bearer {api_key}"})
    except httpx.TimeoutException:
        return None, "The AI model took too long, so this is the standard summary."
    except httpx.HTTPError:
        return None, "The AI model couldn't be reached, so this is the standard summary."
    if r.status_code != 200:
        # Log the status only: the reply can echo parts of the document.
        log.warning("OpenRouter returned HTTP %s", r.status_code)
        return None, "The AI model is unavailable right now, so this is the standard summary."
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        content = None
    parsed = _parse_reply(content or "")
    if parsed is None:
        return None, "The AI model gave an unusable answer, so this is the standard summary."
    if key_points == 0:
        parsed["key_points"] = []
    else:
        parsed["key_points"] = parsed["key_points"][:key_points]
    return parsed, None


# --------------------------------------------------------------------------
# The one function the routes call
# --------------------------------------------------------------------------

async def apply(request: Request, sections: list[dict], body: dict, length: str, key_points: int) -> dict:
    """Swap the extractive summary and key points in `body` for AI-written ones when allowed.
    Always returns a usable body, with an "ai" block saying what happened."""
    plan = (request.headers.get("X-RapidAPI-Subscription") or "").strip().upper()
    user = (request.headers.get("X-RapidAPI-User") or "").strip()
    limited = plan not in FULL_ACCESS_PLANS
    info: dict = {"used": False, "plan": plan or None}

    if limited:
        limit = _basic_limit()
        if not user:
            info["note"] = "AI summaries are included with the Pro and Ultra plans."
            return {**body, "mode": "extractive", "ai": info}
        try:
            used = await run_in_threadpool(_used_this_month, user)
        except Exception as e:
            log.warning("AI usage lookup failed: %s", str(e).splitlines()[0][:200])
            used = None
        if used is None:
            info["note"] = "AI summaries are included with the Pro and Ultra plans."
            return {**body, "mode": "extractive", "ai": info}
        if used >= limit:
            info["note"] = (f"You've used this month's {limit} free AI summaries. "
                            "Upgrade to Pro or Ultra for unlimited AI summaries.")
            info["free_left_this_month"] = 0
            return {**body, "mode": "extractive", "ai": info}

    text, was_cut = document_text(sections, body.get("title"))
    result, reason = await _ask_model(text, length, key_points)
    if result is None:
        info["note"] = reason
        return {**body, "mode": "extractive", "ai": info}

    info["used"] = True
    if was_cut:
        info["note"] = "The document was very long, so the AI read the first part of it."
    if limited:
        try:
            await run_in_threadpool(_count_one, user)
        except Exception as e:
            log.warning("AI usage save failed: %s", str(e).splitlines()[0][:200])
        info["free_left_this_month"] = max(0, _basic_limit() - (used or 0) - 1)
    return {
        **body,
        "mode": "ai",
        "summary": result["summary"],
        "summary_word_count": len(result["summary"].split()),
        "key_points": result["key_points"],
        "ai": info,
    }
