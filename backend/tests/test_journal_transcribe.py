"""Journal transcription order, the redo flow's safety rules and the weave's failure paths."""
import asyncio
import json

import httpx
import pytest

from app import transcribe_service as ts
from app import weave_service
from app.routers import journal


@pytest.fixture
def http(monkeypatch):
    """Route httpx.post by host; record what was sent."""
    calls, answers = [], {}

    def post(url, **kw):
        calls.append((url, kw))
        answer = answers["openai" if "openai" in url else "mlx"]
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(ts.httpx, "post", post)
    monkeypatch.setattr(ts, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(ts, "MLX_TRANSCRIBE_URL", "http://newmini.test/transcribe")
    monkeypatch.setattr(ts, "_cpu", lambda *a: ts.Transcript("cpu text", "whisper-large-v3"))
    return calls, answers


def test_openai_is_first_and_gets_the_names(http):
    calls, answers = http
    answers["openai"] = (200, {"text": " hello "})
    out = ts.transcribe(b"x", ".mp4", ["Jaxon", "Lake Tulloch"])
    assert out == ("hello", "gpt-transcribe")
    assert len(calls) == 1
    sent = calls[0][1]
    assert sent["data"]["keywords[]"] == ["Jaxon", "Lake Tulloch"]
    assert sent["files"]["file"][0] == "audio.mp4"  # no date or key path leaves the house


@pytest.mark.parametrize("failure", [(500, {}), (200, {"text": ""}), httpx.ConnectError("down")])
def test_falls_back_to_newmini_then_cpu(http, failure):
    _, answers = http
    answers["openai"] = failure
    answers["mlx"] = (200, {"text": "local", "model": "qwen"})
    assert ts.transcribe(b"x", ".mp4", []) == ("local", "qwen")
    answers["mlx"] = httpx.ConnectError("down")
    assert ts.transcribe(b"x", ".mp4", []).text == "cpu text"


def test_missing_key_never_calls_openai(http, monkeypatch):
    calls, answers = http
    monkeypatch.setattr(ts, "OPENAI_API_KEY", "")
    answers["mlx"] = (200, {"text": "local", "model": "qwen"})
    assert ts.transcribe(b"x", ".mp4", []).source == "qwen"
    assert all("openai" not in url for url, _ in calls)


def test_redo_uses_both_and_refuses_when_neither_works(http):
    _, answers = http
    answers["openai"] = (200, {"text": "a"})
    answers["mlx"] = (200, {"text": "b", "model": "qwen"})
    assert [t.text for t in ts.transcribe_twice(b"x", ".mp4", [])] == ["a", "b"]
    answers["openai"] = answers["mlx"] = httpx.ConnectError("down")
    with pytest.raises(RuntimeError):
        ts.transcribe_twice(b"x", ".mp4", [])


def test_keywords_drop_what_openai_rejects():
    assert ts.keywords_from(["A<b>", "two\nlines", "  ", "Kammi"]) == ["A b", "two lines", "Kammi"]


# ── Weave ─────────────────────────────────────────────────────────────────────

def test_two_versions_of_a_take_are_labelled():
    text = weave_service._build_input([["one"], ["heard a", "heard b"]])
    assert "--- Take 1 ---\none" in text
    assert "--- Take 2, version A ---\nheard a" in text
    assert "--- Take 2, version B ---\nheard b" in text


def _claude_answers(monkeypatch, body):
    sent = {}

    def handler(request):
        sent.update(json.loads(request.content))
        return httpx.Response(200, json=body)

    real = httpx.AsyncClient
    monkeypatch.setattr(weave_service, "ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(weave_service, "WEAVE_PROVIDER", "claude")
    monkeypatch.setattr(weave_service.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return sent


def test_weave_reads_past_thinking_and_leaves_it_room(monkeypatch):
    sent = _claude_answers(monkeypatch, {"stop_reason": "end_turn", "content": [
        {"type": "thinking", "thinking": "", "signature": "s"},
        {"type": "text", "text": '{"narrative": "Fine day.", "drift_flags": []}'}]})
    out = asyncio.run(weave_service.weave_day(["fine day"]))
    assert out["narrative"] == "Fine day."
    assert sent["max_tokens"] == 24000 + weave_service.THINKING_HEADROOM


def test_cut_off_weave_keeps_the_raw_words(monkeypatch):
    _claude_answers(monkeypatch, {"stop_reason": "max_tokens", "content": [{"type": "text", "text": '{"narr'}]})
    out = asyncio.run(weave_service.weave_day([["heard a", "heard b"]]))
    assert out["narrative"] == "heard a"  # not both versions
    assert out["drift_score"] == weave_service.FAILED_WEAVE_SCORE


# ── Page ──────────────────────────────────────────────────────────────────────

def _page(**over):
    entry = {"status": "processed", "narrative": "Text.", "redo_state": None} | over
    return journal._read_only_page("Day", entry, "", "tok", over.get("prev", False))


def test_redo_controls():
    assert 'data-act="redo"' in _page() and "switch-version" not in _page()
    assert "switch-version" in _page(prev=True)
    assert "did not work" in _page(redo_state="failed")
    running = _page(redo_state="running")
    assert "data-act" not in running and "again" in running
    assert "data-act" not in _page(status="submitted", narrative=None)


def test_recorder_turns_the_noise_filter_off():
    from datetime import date
    html = journal._recording_page("tok", date.today(), "Day")
    assert "noiseSuppression: false" in html and "echoCancellation: false" in html
