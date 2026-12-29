"""Project names in the public Claude usage section (portfolio-site-129).

A transcript directory tree is built on disk and scanned with the real
functions, so these cover what /api/v1/claude/usage lists under "projects".
"""
import json
from datetime import datetime, timezone

import pytest

from app import claude_usage_scan
from app.routers import claude_usage as cu

SESSION = "0b0b0b0b-1111-2222-3333-444444444444"


def _write(path, session, output_tokens, day=None):
    """One assistant message with usage, dated today unless told otherwise."""
    ts = (day or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z")
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "type": "assistant",
        "sessionId": session,
        "timestamp": ts,
        "message": {"model": "claude-opus-4", "usage": {"input_tokens": 0, "output_tokens": output_tokens}},
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(cu, "PROJECT_LABELS", {})
    monkeypatch.setattr(_DIRS, "dirs", [tmp_path])
    return tmp_path


class _DIRS:
    dirs: list = []


def _scan():
    """What the host job scans (the api itself no longer reads transcripts)."""
    return claude_usage_scan.scan_jsonl(_DIRS.dirs, cu.LOCAL_TZ)


def _names(result):
    return {p["name"]: p for p in result["projects"]}


def _scan_and_build():
    scan = _scan()
    return scan, cu._build_result(scan["days"], scan["models"], scan["projects"], scan["home_users"])


def test_subagent_and_workflow_transcripts_count_as_their_project(data_dir):
    app = data_dir / "-Users-me-dev-My-App"
    _write(app / f"{SESSION}.jsonl", "s1", 100)
    _write(app / SESSION / "subagents" / "agent-a1.jsonl", "s1", 30)
    _write(app / SESSION / "subagents" / "workflows" / "wf_e1f16021-2f6" / "agent-b2.jsonl", "s1", 7)

    scan, result = _scan_and_build()

    assert set(scan["projects"]) == {"My-App"}
    projects = _names(result)
    assert set(projects) == {"My-App"}
    assert projects["My-App"]["tokens"] == 137
    assert projects["My-App"]["sessions"] == 1
    assert result["summary"]["most_active_project"] == "My-App"


def test_home_directory_is_not_listed_but_still_counts_in_totals(data_dir):
    _write(data_dir / "-Users-me" / "a.jsonl", "home", 50)
    _write(data_dir / "-Users-me-dev" / "b.jsonl", "dev", 20)
    _write(data_dir / "-Users-me-dev-My-App" / "c.jsonl", "app", 5)

    scan, result = _scan_and_build()

    assert scan["home_users"] == {"me"}
    assert set(_names(result)) == {"My-App"}
    assert result["summary"]["total_tokens"] == 75
    assert result["summary"]["total_sessions"] == 3


def test_account_name_is_not_part_of_a_project_name(data_dir):
    _write(data_dir / "-Users-me-tool" / "a.jsonl", "s", 10)

    scan, result = _scan_and_build()

    # The stored label is unchanged, so history already saved under it lines up.
    assert set(scan["projects"]) == {"me-tool"}
    assert set(_names(result)) == {"tool"}


def test_worktree_and_hidden_directories_fold_into_the_parent(data_dir):
    _write(data_dir / "-Users-me-dev-My-App" / "a.jsonl", "s1", 10)
    _write(data_dir / "-Users-me-dev-My-App--claude-worktrees-fix-thing-abc123" / "b.jsonl", "s2", 4)
    _write(data_dir / "-Users-me--claude" / "c.jsonl", "s3", 1)

    _, result = _scan_and_build()

    projects = _names(result)
    assert set(projects) == {"My-App"}
    assert projects["My-App"]["tokens"] == 14
    assert projects["My-App"]["sessions"] == 2


def test_one_mapping_renames_merges_and_hides(data_dir, monkeypatch):
    _write(data_dir / "-Users-me-docker-services-deck" / "a.jsonl", "s1", 10)
    _write(data_dir / "-Users-me-Desktop-deck" / "b.jsonl", "s2", 5)
    _write(data_dir / "-Users-me-dev-Secret-Thing" / "c.jsonl", "s3", 99)
    _write(data_dir / "-Users-me-dev-My-App" / "d.jsonl", "s4", 1)
    monkeypatch.setattr(cu, "PROJECT_LABELS", {
        "services-deck": "deck",
        "Secret-Thing": None,
        "My-App": "My App",
    })

    _, result = _scan_and_build()

    projects = _names(result)
    assert set(projects) == {"deck", "My App"}
    assert projects["deck"]["tokens"] == 15
    assert projects["deck"]["sessions"] == 2
    assert result["summary"]["most_active_project"] == "deck"
    # Hidden from the list only: the totals still include it.
    assert result["summary"]["total_tokens"] == 115


def test_a_mapping_entry_can_use_the_name_without_the_account(data_dir, monkeypatch):
    _write(data_dir / "-Users-me-tool" / "a.jsonl", "s", 10)
    monkeypatch.setattr(cu, "PROJECT_LABELS", {"tool": None})

    _, result = _scan_and_build()

    assert result["projects"] == []
    assert result["summary"]["most_active_project"] is None


def test_labels_saved_by_the_old_rule_are_cleaned_when_history_is_restored(data_dir):
    """Rows restored from claude_usage_breakdown_days keep the labels they were
    saved with: `subagents`, `wf_*`, the bare account name, `<account>-<project>`."""
    _write(data_dir / "-Users-me-dev-My-App" / "a.jsonl", "s1", 10)
    scan = _scan()
    projects = scan["projects"]

    def restored(tokens):
        return {"tokens": tokens, "cost_cents": float(tokens), "sessions": set(), "extra_sessions": 2,
                "days": {"2026-01-05": {"tokens": tokens, "cost_cents": float(tokens), "sessions": set()}}}

    for label, tokens in (("subagents", 900), ("wf_e1f16021-2f6", 800), ("me", 700), ("-", 600),
                          ("me-tool", 40), ("My-App", 5)):
        if label in projects:
            projects[label]["tokens"] += tokens
            projects[label]["cost_cents"] += tokens
            projects[label]["extra_sessions"] = 2
            projects[label]["days"]["2026-01-05"] = {"tokens": tokens, "cost_cents": float(tokens), "sessions": set()}
        else:
            projects[label] = restored(tokens)

    result = cu._build_result(scan["days"], scan["models"], projects, scan["home_users"])

    listed = _names(result)
    assert set(listed) == {"My-App", "tool"}
    assert listed["My-App"]["tokens"] == 15
    assert listed["My-App"]["sessions"] == 3
    assert listed["My-App"]["active_days"] == 2
    assert listed["tool"]["sessions"] == 2


def test_project_key_is_unchanged_for_directories_that_already_have_history():
    # These are the labels the previous rule produced for a top-level
    # transcript; changing them would split a project's saved history in two.
    assert cu._project_key("-Users-me-dev-My-App") == "My-App"
    assert cu._project_key("-Users-me-docker-services-deck") == "services-deck"
    assert cu._project_key("-Users-me-tool") == "me-tool"
    assert cu._project_key("-Users-me") == "me"
    assert cu._project_key("-") == "-"


def test_shipped_mapping_values_are_names_or_none():
    for key, value in cu.PROJECT_LABELS.items():
        assert key and (value is None or value.strip())
