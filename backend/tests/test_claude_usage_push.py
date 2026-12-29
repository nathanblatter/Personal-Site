"""The api no longer reads Claude transcripts (portfolio-site-115).

A host job scans them and pushes counts; the api builds /claude/usage from the
stored counts. These tests feed one transcript tree through the computation
the api used to run in place (scan, merge saved history, build) and through
the new path (scan on the host, reduce to counts, JSON, validate, rebuild,
merge, build) and require the same answer, to the cent.
"""
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import claude_usage_scan as scan_mod
from app import main
from app.routers import claude_usage as cu

SECRET_TEXT = "sk-pasted-secret-in-a-transcript"
NOW = datetime.now(timezone.utc)


def _write(path, session, model, day, **usage):
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "type": "assistant",
        "sessionId": session,
        "cwd": "/Users/me/dev/My-App",
        "timestamp": day.isoformat().replace("+00:00", "Z"),
        "message": {"model": model, "usage": usage, "content": [{"type": "text", "text": SECRET_TEXT}]},
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"content": SECRET_TEXT}}) + "\n")
        f.write(json.dumps(line) + "\n")


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """Two machines' transcript folders: several models and days, cache
    tokens (fractional cents), a subagent, a worktree, a home-directory
    session, and one session that touched two labels shown under one name."""
    monkeypatch.setattr(cu, "PROJECT_LABELS", {"services-deck": "deck", "old-deck": "deck", "tool": None})
    mini, laptop = tmp_path / "mini", tmp_path / "laptop"
    d = lambda n: NOW - timedelta(days=n)  # noqa: E731

    app = mini / "-Users-me-dev-My-App"
    _write(app / "zq9-app-1.jsonl", "zq9-app-1", "claude-opus-4-8", d(0), input_tokens=1201, output_tokens=377,
           cache_creation_input_tokens=9013, cache_read_input_tokens=120007)
    _write(app / "zq9-app-1.jsonl", "zq9-app-1", "claude-sonnet-5-6", d(1), input_tokens=17, output_tokens=5003,
           cache_read_input_tokens=33331)
    _write(app / "zq9-app-1" / "subagents" / "agent-a.jsonl", "zq9-app-1", "claude-haiku-5-5", d(0),
           input_tokens=7, output_tokens=911)
    _write(mini / "-Users-me-dev-My-App--claude-worktrees-x" / "zq9-app-2.jsonl", "zq9-app-2", "claude-fable-5-2",
           d(3), input_tokens=3, output_tokens=1013, cache_creation_input_tokens=7001)
    _write(laptop / "-Users-me-dev-My-App" / "zq9-app-3.jsonl", "zq9-app-3", "claude-opus-4-8", d(40),
           input_tokens=11, output_tokens=2203)

    # One session id under two labels that PROJECT_LABELS shows as "deck".
    _write(mini / "-Users-me-docker-services-deck" / "zq9-deck.jsonl", "zq9-deck", "claude-opus-4-8", d(2),
           input_tokens=5, output_tokens=701, cache_read_input_tokens=99991)
    _write(laptop / "-Users-me-dev-old-deck" / "zq9-deck.jsonl", "zq9-deck", "claude-opus-4-8", d(2),
           input_tokens=5, output_tokens=303)
    _write(laptop / "-Users-me-dev-old-deck" / "zq9-deck-2.jsonl", "zq9-deck-2", "some-other-model", d(5),
           input_tokens=1, output_tokens=2)

    _write(mini / "-Users-me" / "zq9-home.jsonl", "zq9-home", "claude-opus-4-8", d(0), input_tokens=9, output_tokens=13)
    _write(mini / "-Users-me-tool" / "zq9-tool.jsonl", "zq9-tool", "claude-sonnet-5-6", d(1),
           input_tokens=2, output_tokens=40)
    _write(mini / "-Users-me-notes" / "zq9-notes.jsonl", "zq9-notes", "claude-sonnet-5-6", d(1),
           input_tokens=2, output_tokens=77)
    return [mini, laptop]


def _history():
    """Saved days older than anything in the tree, plus one day the tree also
    has (the scan wins for that one)."""
    old_day = (NOW - timedelta(days=200)).astimezone(cu.LOCAL_TZ).date().isoformat()
    today = NOW.astimezone(cu.LOCAL_TZ).date().isoformat()
    day_rows = [
        SimpleNamespace(date=old_day, tokens=5000, cost_cents=321, sessions=4),
        SimpleNamespace(date=today, tokens=1, cost_cents=1, sessions=1),
    ]
    breakdown_rows = [
        SimpleNamespace(date=old_day, kind="model", name="claude-opus-4-8", tokens=4000, cost_cents=300, sessions=3),
        SimpleNamespace(date=old_day, kind="model", name="claude-3-retired", tokens=1000, cost_cents=21, sessions=1),
        SimpleNamespace(date=old_day, kind="project", name="My-App", tokens=3000, cost_cents=200, sessions=2),
        SimpleNamespace(date=old_day, kind="project", name="subagents", tokens=1500, cost_cents=100, sessions=1),
        SimpleNamespace(date=old_day, kind="project", name="me-gone", tokens=500, cost_cents=21, sessions=1),
    ]
    return day_rows, breakdown_rows


def _answer(scan):
    """What GET /claude/usage does with a scan and the history tables."""
    day_rows, breakdown_rows = _history()
    restored = {r.date for r in day_rows if r.date not in scan["days"]}
    home_users = scan["home_users"]
    days, models_agg, projects = cu._merge_history(scan, day_rows, [r for r in breakdown_rows if r.date in restored])
    return cu._build_result(days, models_agg, projects, home_users)


def _through_the_wire(scan):
    """Host side then api side, with real JSON in between (twice: the request
    body, then the JSON column)."""
    body = json.dumps(scan_mod.scan_to_payload(scan))
    stored = json.loads(json.dumps(cu.UsageScan.model_validate_json(body).model_dump()))
    return body, cu.payload_to_scan(stored)


def test_pushed_counts_give_the_same_answer_as_scanning_in_place(tree):
    in_place = _answer(scan_mod.scan_jsonl(tree, cu.LOCAL_TZ))
    _, rebuilt = _through_the_wire(scan_mod.scan_jsonl(tree, cu.LOCAL_TZ))
    pushed = _answer(rebuilt)

    assert pushed == in_place
    # The fixture exercises what it claims to.
    names = {p["name"]: p for p in in_place["projects"]}
    assert set(names) == {"My-App", "deck", "notes", "gone"}
    assert names["deck"]["sessions"] == 2          # zq9-deck counted once across two labels
    assert names["My-App"]["sessions"] == 3 + 2    # three live, two restored
    assert in_place["summary"]["total_tokens"] > 5000
    assert {m["name"] for m in in_place["models"]} >= {"claude-3-retired", "some-other-model"}


def test_history_rows_written_from_a_push_match_the_old_snapshot(tree):
    """claude_usage_days / claude_usage_breakdown_days get the rows the api's
    own daily snapshot used to write."""
    _, rebuilt = _through_the_wire(scan_mod.scan_jsonl(tree, cu.LOCAL_TZ))
    assert cu._snapshot_rows(rebuilt, "t") == cu._snapshot_rows(scan_mod.scan_jsonl(tree, cu.LOCAL_TZ), "t")
    day_rows, breakdown_rows = cu._snapshot_rows(rebuilt, "t")
    assert day_rows and {r["kind"] for r in breakdown_rows} == {"model", "project"}


def test_payload_is_counts_only(tree):
    body, _ = _through_the_wire(scan_mod.scan_jsonl(tree, cu.LOCAL_TZ))
    assert SECRET_TEXT not in body
    for session in ("zq9-app-1", "zq9-deck", "zq9-home", "zq9-tool"):
        assert session not in body
    assert "/Users/" not in body and "cwd" not in body

    def leaves(node):
        if isinstance(node, dict):
            for v in node.values():
                yield from leaves(v)
        elif isinstance(node, list):
            for v in node:
                yield from leaves(v)
        else:
            yield node

    payload = json.loads(body)
    labels = set(payload["projects"]) | set(payload["models"]) | set(payload["home_users"])
    dates = {d for agg in payload["models"].values() for d in agg["days"]}
    strings = {v for v in leaves(payload) if isinstance(v, str)}
    assert strings <= labels | dates | {payload["generated_at"]}


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(transcript="hello"),
    lambda p: p["days"].update({"2026-01-01": {"tokens": 1, "cost_cents": 0, "sessions": 0, "text": "hi"}}),
    lambda p: next(iter(p["projects"].values())).update(sessions_ids=["a"]),
    lambda p: p.update(days={}),
    lambda p: p["days"].update({"yesterday": {"tokens": 1, "cost_cents": 0, "sessions": 0}}),
    lambda p: p["days"].update({"2026-01-01": {"tokens": -1, "cost_cents": 0, "sessions": 0}}),
])
def test_push_with_anything_but_counts_is_refused(tree, mutate):
    payload = scan_mod.scan_to_payload(scan_mod.scan_jsonl(tree, cu.LOCAL_TZ))
    cu.UsageScan.model_validate(payload)
    mutate(payload)
    with pytest.raises(ValidationError):
        cu.UsageScan.model_validate(payload)


def test_before_the_first_push_the_answer_comes_from_saved_history(tree):
    """Deployed, host job not installed yet: no stored scan. The section shows
    what the last snapshot saved, with the account name still hidden."""
    saved_days, saved_breakdown = cu._snapshot_rows(scan_mod.scan_jsonl(tree, cu.LOCAL_TZ), "t")
    day_rows = [SimpleNamespace(**r) for r in saved_days]
    breakdown_rows = [SimpleNamespace(**r) for r in saved_breakdown]

    scan = cu.empty_scan()
    home_users = cu._home_users_in_history({r.name for r in breakdown_rows if r.kind == "project"})
    days, models_agg, projects = cu._merge_history(scan, day_rows, breakdown_rows)
    fallback = cu._build_result(days, models_agg, projects, home_users)

    live = _through_the_wire(scan_mod.scan_jsonl(tree, cu.LOCAL_TZ))[1]
    d, m, p = cu._merge_history(live, [], [])
    current = cu._build_result(d, m, p, live["home_users"])

    assert home_users == {"me"}
    assert [x["name"] for x in fallback["projects"]] == [x["name"] for x in current["projects"]]
    for key in ("total_tokens", "total_sessions", "active_days", "streak", "longest_streak",
                "first_active_day", "last_active_day", "most_active_project"):
        assert fallback["summary"][key] == current["summary"][key], key
    # Saved rows hold whole cents per day, so money can be off by rounding only.
    assert abs(fallback["summary"]["total_cost_cents"] - current["summary"]["total_cost_cents"]) <= len(days)
    assert [x["tokens"] for x in fallback["projects"]] == [x["tokens"] for x in current["projects"]]


# --- the route ----------------------------------------------------------------

client = TestClient(main.app)  # no lifespan; these requests stop before the database


def test_push_from_a_stale_host_copy_is_refused(tree, monkeypatch):
    monkeypatch.setenv("HEALTH_INGEST_API_KEY", "host-key")
    payload = scan_mod.scan_to_payload(scan_mod.scan_jsonl(tree, cu.LOCAL_TZ))
    payload["version"] = scan_mod.SCAN_VERSION + 1
    r = client.post("/api/v1/claude/usage", json=payload, headers={"X-API-KEY": "host-key"})
    assert r.status_code == 409

    payload["version"] = scan_mod.SCAN_VERSION
    payload["days"] = {}
    r = client.post("/api/v1/claude/usage", json=payload, headers={"X-API-KEY": "host-key"})
    assert r.status_code == 422


def test_the_api_has_no_way_to_read_transcripts():
    assert not hasattr(cu, "_scan_jsonl") and not hasattr(cu, "CLAUDE_DATA_DIRS")
    paths = {(m, r.path) for r in cu.router.routes for m in r.methods}
    assert paths == {("GET", "/claude/usage"), ("POST", "/claude/usage")}
    compose_path = os.path.join(os.path.dirname(__file__), "..", "docker-compose.prod.yml")
    if os.path.exists(compose_path):  # not in the image CI tests in
        with open(compose_path, encoding="utf-8") as f:
            compose = f.read()
        assert "/.claude" not in compose and "claude_data" not in compose.lower()


# --- the host job, run as the script launchd runs ---------------------------

class _Capture(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Capture.seen.append((self.path, dict(self.headers), body))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    _Capture.seen = []
    server = HTTPServer(("127.0.0.1", 0), _Capture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def _run_job(tmp_path, site, dirs, key="host-key"):
    env_file = tmp_path / "job.env"
    env_file.write_text(f"HEALTH_INGEST_API_KEY={key}\n" if key else "")
    env = {
        "PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "TZ": os.environ.get("TZ", "America/Denver"),
        "CLAUDE_USAGE_ENV_FILE": str(env_file), "SITE_URL": site,
        "CLAUDE_DATA_DIRS": ",".join(str(d) for d in dirs),
    }
    return subprocess.run([sys.executable, scan_mod.__file__], env=env, capture_output=True, text=True, timeout=60)


def test_host_job_posts_counts_with_the_key(tree, tmp_path, site):
    done = _run_job(tmp_path, site, tree)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "host-key" not in done.stdout + done.stderr

    (path, headers, body), = _Capture.seen
    assert path == "/api/v1/claude/usage"
    assert {k.lower(): v for k, v in headers.items()}["x-api-key"] == "host-key"
    assert SECRET_TEXT.encode() not in body and b"zq9-app-1" not in body
    sent = cu.UsageScan.model_validate_json(body).model_dump()
    expected = scan_mod.scan_to_payload(scan_mod.scan_jsonl(tree, cu.LOCAL_TZ))
    sent.pop("generated_at"), expected.pop("generated_at")
    assert sent == expected


def test_host_job_sends_nothing_when_it_finds_no_usage_or_has_no_key(tree, tmp_path, site):
    assert _run_job(tmp_path, site, [tmp_path / "missing"]).returncode == 1
    assert _run_job(tmp_path, site, tree, key="").returncode == 1
    assert _Capture.seen == []
