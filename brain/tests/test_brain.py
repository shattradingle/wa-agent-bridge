from __future__ import annotations

import io
import json
import subprocess
from urllib.error import HTTPError

import pytest

from brain.context import search_context
from brain.gate import ALLOWED_KINDS, URGENT_KINDS, approval_intent, evaluate
from brain.llm import (
    LLMError,
    PromptContext,
    build_prompt,
    build_system_prompt,
    call_role,
    detect_mode,
    generate_reply,
    looks_like_meta,
)
from brain.sanitize import notification_line, sanitize_text, wants_detail


class FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def read(self, _limit: int) -> bytes:
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None


def test_gate_blocks_noise_kinds() -> None:
    for kind in ("cron", "build", "info", "digest", "fyi", "spam"):
        decision = evaluate(kind, now=1000.0, last_batch_ts=None)
        assert decision.status == "suppressed"
        assert not decision.allowed


def test_gate_allows_all_five_kinds() -> None:
    expected = {"decision_now", "money_reply", "person_reply", "deadline_24h", "stale_check"}
    assert expected == ALLOWED_KINDS
    for kind in ALLOWED_KINDS:
        decision = evaluate(kind, now=1000.0, last_batch_ts=None)
        assert decision.status == "sent"
        assert decision.allowed


def test_gate_batches_non_urgent_within_cooldown() -> None:
    now = 2000.0
    for kind in ("decision_now", "stale_check"):
        decision = evaluate(kind, now=now, last_batch_ts=now - 60, cooldown_s=1800)
        assert decision.status == "batched"
        assert not decision.allowed
    for kind in URGENT_KINDS:
        decision = evaluate(kind, now=now, last_batch_ts=now - 60, cooldown_s=1800)
        assert decision.status == "sent"
        assert decision.allowed


def test_gate_cooldown_expires() -> None:
    decision = evaluate("decision_now", now=5000.0, last_batch_ts=1000.0, cooldown_s=1800)
    assert decision.status == "sent"


def test_gate_ignored_item_never_repings() -> None:
    decision = evaluate("decision_now", ignored=True, now=5000.0, last_batch_ts=None)
    assert decision.status == "paused"
    assert not decision.allowed


def test_approval_intent_is_conservative() -> None:
    assert approval_intent("yes do it") == "approved"
    assert approval_intent("ok") == "approved"
    assert approval_intent("yea") == "approved"
    assert approval_intent(" YEA ") == "approved"
    assert approval_intent("yea but not yet") is None
    assert approval_intent("nah") == "declined"
    assert approval_intent("no thanks") == "declined"
    assert approval_intent("no idea what you mean") is None
    assert approval_intent("what about the other thing") is None


def test_approval_intent_handles_mixed_approval_and_question() -> None:
    assert approval_intent("yea ok sure, btw wdym") == "approved"
    assert approval_intent("sure, what does that mean") == "approved"
    assert approval_intent("no, wdym") == "declined"
    assert approval_intent("maybe yea idk") is None
    assert approval_intent("idk maybe, wdym") is None
    assert wants_detail("yea ok sure, btw wdym")


def test_sanitizer_strips_markdown_paths_and_dashes() -> None:
    raw = (
        "## Update\n**Hey** — check /home/operator/STATE.md; it works\n"
        "- one thing\n- two things\n```python\nprint(1)\n```"
    )
    out = sanitize_text(raw)
    assert out == out.lower()
    for forbidden in ("#", "**", "`", "/home", "\u2014", ";", "\n", "- "):
        assert forbidden not in out
    assert out


def test_sanitizer_preserves_detail_when_asked() -> None:
    raw = "## Steps\n- read `/home/operator/STATE.md`\n- then rename it"
    out = sanitize_text(raw, allow_detail=True)
    assert "/home/operator/STATE.md" in out
    assert "##" in out
    assert "\n" in out


def test_sanitizer_handles_empty_and_truncation() -> None:
    assert sanitize_text("") == ""
    long = "first sentence. " * 40
    out = sanitize_text(long, max_chars=120)
    assert len(out) <= 121
    assert out.endswith(".")


def test_sanitizer_strips_more_abs_paths_but_keeps_normal_slashes() -> None:
    raw = "read /etc/passwd and /usr/local/bin/x but 24/7 and 3/4 are fine; yes/no too"
    out = sanitize_text(raw)
    assert "/etc/passwd" not in out and "/usr/local" not in out
    for kept in ("24/7", "3/4", "yes/no"):
        assert kept in out
    assert "qwen3.8-flash" in sanitize_text("i run qwen3.8-flash")


def test_prompt_includes_quoted_and_context_hits() -> None:
    context = PromptContext(
        quoted="ship the build tonight",
        context_hits="- RELEASE CHECKLIST (note): docker smoke pipeline",
    )
    prompt = build_prompt("wdym", context)
    assert "replying to: ship the build tonight" in prompt
    assert "indexed context hits" in prompt and "RELEASE CHECKLIST" in prompt


def test_system_prompt_forbids_bluffing() -> None:
    system = build_system_prompt("casual")
    assert "never invent or bluff" in system
    advisor = build_system_prompt("advisor")
    assert "technical advisor" in advisor


def test_search_context_needs_three_meaningful_words_and_bin() -> None:
    calls: list[list[str]] = []

    def runner(cmd, **_kwargs):
        calls.append(cmd)
        raise AssertionError("must not search for a short query")

    assert search_context("what is this", search_bin="search-idx", runner=runner) == ""
    assert search_context("what is image", search_bin="search-idx", runner=runner) == ""
    assert search_context("docker build release pipeline", search_bin="", runner=runner) == ""
    assert calls == []


def test_search_context_parses_top_hits_and_caps_chars() -> None:
    rows = [
        {"path": "/notes/RELEASE_NOTES.md", "layer": "note", "snippet": "x" * 100},
        {"path": "/notes/deploy_service/SPEC.md", "layer": "note", "snippet": "docker pipeline"},
        {"path": "/notes/THIRD.md", "layer": "state", "snippet": "third"},
        {"path": "/notes/FOURTH.md", "layer": "note", "snippet": "ignored"},
    ]

    class Proc:
        returncode = 0
        stdout = json.dumps(rows)

    def runner(_cmd, **_kwargs):
        return Proc()

    out = search_context(
        "docker release deployment pipeline",
        search_bin="search-idx",
        runner=runner,
        timeout=1.5,
    )
    assert len(out) <= 450
    assert "RELEASE NOTES" in out and "docker pipeline" in out
    assert "ignored" not in out


def test_search_context_degrades_on_timeout_and_missing_binary() -> None:
    def timeout(_cmd, **_kwargs):
        raise subprocess.TimeoutExpired("search-idx", 1.5)

    def missing(_cmd, **_kwargs):
        raise FileNotFoundError("search-idx")

    query = "docker release deployment pipeline"
    assert search_context(query, search_bin="search-idx", runner=timeout) == ""
    assert search_context(query, search_bin="search-idx", runner=missing) == ""


def test_detail_triggers() -> None:
    for text in ("wdym", "explain that", "why", "show path", "detail pls"):
        assert wants_detail(text)
    assert not wants_detail("yo whats up")
    assert not wants_detail("send it")


def test_mode_detection() -> None:
    assert detect_mode("yo whats up") == "casual"
    assert detect_mode("should i pick postgres or sqlite?") == "advisor"
    assert detect_mode("which is better for postgres backups") == "advisor"
    assert detect_mode("is it worth upgrading") == "advisor"


def test_prompt_contains_context() -> None:
    context = PromptContext(
        turns=(("user", "hi"), ("assistant", "yo")),
        pending=("decision_now: pick deployment target",),
        state="state line",
        context_note="context line",
    )
    prompt = build_prompt("next move?", context)
    assert "hi" in prompt
    assert "decision_now" in prompt
    assert "state line" in prompt
    assert prompt.rstrip().endswith("operator text: next move?")


def test_call_role_failure_modes() -> None:
    def empty(_req, timeout):
        body = json.dumps({"choices": [{"message": {"content": "  "}}]}).encode()
        return FakeHTTPResponse(body)

    with pytest.raises(LLMError, match="empty"):
        call_role("fast", "sys", "prompt", llm_url="http://localhost:11434/v1", opener=empty)

    def broken(req, timeout):
        raise HTTPError(req.full_url, 502, "bad gateway", {}, io.BytesIO(b"upstream down"))

    with pytest.raises(LLMError, match="502"):
        call_role("fast", "sys", "prompt", llm_url="http://localhost:11434/v1", opener=broken)

    def timeout(_req, timeout):
        raise TimeoutError("timed out")

    with pytest.raises(LLMError, match="request failed"):
        call_role("fast", "sys", "prompt", llm_url="http://localhost:11434/v1", opener=timeout)


def test_generate_reply_retries_task_narration() -> None:
    replies = iter(
        [
            'We need to respond to user: "yo whats up" with one short sentence.',
            "hey not much",
        ]
    )

    def opener(_req, timeout):
        body = json.dumps({"choices": [{"message": {"content": next(replies)}}]}).encode()
        return FakeHTTPResponse(body)

    out = generate_reply(
        "yo whats up",
        PromptContext(),
        llm_url="http://localhost:11434/v1",
        opener=opener,
    )
    assert out == "hey not much"
    assert looks_like_meta("we need to respond to user")


def test_generate_reply_raises_when_model_never_stops_narrating() -> None:
    def opener(_req, timeout):
        body = json.dumps({"choices": [{"message": {"content": 'Output only: "hello"'}}]}).encode()
        return FakeHTTPResponse(body)

    with pytest.raises(LLMError, match="describing the task"):
        generate_reply(
            "yo",
            PromptContext(),
            llm_url="http://localhost:11434/v1",
            opener=opener,
            attempts=2,
        )


def test_notification_line_is_plain() -> None:
    line = notification_line("money_reply", "**Invoice** paid", "/home/operator/x")
    assert "**" not in line and "/home" not in line
    assert line == line.lower()
    assert len(line.splitlines()) == 1
