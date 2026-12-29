#!/usr/bin/env python3
"""Claude Code usage: scan the transcript folders and reduce them to counts.

This one file is two things, on purpose, so the numbers cannot drift apart:

* a module the api imports (`scan_jsonl`, `scan_to_payload`, `payload_to_scan`);
* the host job. Run as a script on the Mac mini (launchd, see
  scripts/com.nathanblatter.claude-usage.plist) it scans ~/.claude/projects and
  ~/.claude-laptop/projects and POSTs the result to the site.

The api container has no access to the transcripts (portfolio-site-115): they
can hold pasted secrets, and the api faces the internet. What leaves the host
is only what `scan_to_payload` builds: token, cost and session COUNTS per day,
per model and per project label. No message text, no file paths, no session
ids.

Standard library only, and it has to run under the system interpreter
(/usr/bin/python3, Python 3.9) with no venv.

Script env (first file to set a key wins; the environment beats the files):
  CLAUDE_USAGE_ENV_FILE, ~/.config/deep-work.env
Required: HEALTH_INGEST_API_KEY
Optional: SITE_URL, CLAUDE_DATA_DIRS, TZ
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# Bump when the scan or the payload changes shape. The api refuses a push from
# a host copy with another version, so a stale ~/bin copy fails loudly in its
# log and the site keeps the last good numbers.
SCAN_VERSION = 1

PRICING = {
    "claude-fable": {"input": 30.00, "output": 150.00, "cache_create": 37.50, "cache_read": 3.00},
    "claude-opus":   {"input": 15.00, "output": 75.00, "cache_create": 18.75, "cache_read": 1.50},
    "claude-sonnet": {"input":  3.00, "output": 15.00, "cache_create":  3.75, "cache_read": 0.30},
    "claude-haiku":  {"input":  0.80, "output":  4.00, "cache_create":  1.00, "cache_read": 0.08},
}


def _get_pricing(model: str) -> dict | None:
    for prefix, rates in PRICING.items():
        if model.startswith(prefix):
            return rates
    return None


_SKIP_PARTS = {"", "Users", "home", "Desktop", "Documents", "Projects", "code", "dev", "workspace"}
_HOME_USER_RE = re.compile(r"^-(?:Users|home)-([^-]+)")


def _project_dir(jsonl_path: Path, data_dir: Path) -> str:
    """The project directory a transcript belongs to: the first directory
    under the data dir. Subagent and workflow transcripts sit deeper
    (<project>/<session>/subagents/...) and belong to that same project."""
    try:
        rel = jsonl_path.relative_to(data_dir).parts
    except ValueError:
        rel = ()
    return rel[0] if len(rel) > 1 else jsonl_path.parent.name


def _project_key(dir_name: str) -> str:
    """Stable label for a project directory such as `-Users-me-dev-My-App`.

    Claude Code writes the working directory with every separator turned into
    `-`, so the path cannot be recovered exactly; the label is the last two
    words that are not path furniture. This is also the name stored in
    claude_usage_breakdown_days, so it must not change for a directory that
    already has history. `--` marks a hidden directory (`/.claude/worktrees/…`):
    everything from there on is dropped so a worktree counts as its project.
    """
    head = dir_name.split("--", 1)[0] or dir_name
    meaningful = [p for p in head.split("-") if p and p not in _SKIP_PARTS]
    if not meaningful:
        return dir_name
    return "-".join(meaningful[-2:]) if len(meaningful) >= 2 else meaningful[-1]


def _home_user(dir_name: str) -> str | None:
    """The account name in a project directory name (`-Users-<name>-...`)."""
    m = _HOME_USER_RE.match(dir_name)
    return m.group(1) if m else None


def scan_jsonl(data_dirs, tz) -> dict:
    """Scan JSONL files and return raw aggregations (no DB, no cache)."""
    days: dict[str, dict] = {}
    models_agg: dict[str, dict] = {}
    projects: dict[str, dict] = {}
    home_users: set[str] = set()

    for data_dir in data_dirs:
        if not data_dir.exists():
            continue
        for jsonl_file in data_dir.rglob("*.jsonl"):
            if "memory" in jsonl_file.parts:
                continue

            project_dir = _project_dir(jsonl_file, data_dir)
            project = _project_key(project_dir)
            user = _home_user(project_dir)
            if user:
                home_users.add(user)

            try:
                with open(jsonl_file, encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            msg = json.loads(line)
                        except json.JSONDecodeError:
                            continue

                        if msg.get("type") != "assistant":
                            continue

                        message = msg.get("message", {})
                        usage = message.get("usage")
                        if not usage or not usage.get("output_tokens"):
                            continue

                        model = message.get("model", "unknown")
                        session_id = msg.get("sessionId", "")
                        ts = msg.get("timestamp", "")

                        try:
                            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                            day_str = dt.astimezone(tz).date().isoformat()
                        except (ValueError, AttributeError):
                            continue

                        input_t = usage.get("input_tokens", 0) or 0
                        output_t = usage.get("output_tokens", 0) or 0
                        cache_create_t = usage.get("cache_creation_input_tokens", 0) or 0
                        cache_read_t = usage.get("cache_read_input_tokens", 0) or 0
                        total_tokens = input_t + output_t + cache_create_t + cache_read_t

                        rates = _get_pricing(model)
                        cost_cents = 0.0
                        if rates:
                            cost_cents = (
                                input_t * rates["input"] / 1_000_000
                                + output_t * rates["output"] / 1_000_000
                                + cache_create_t * rates["cache_create"] / 1_000_000
                                + cache_read_t * rates["cache_read"] / 1_000_000
                            ) * 100

                        if day_str not in days:
                            days[day_str] = {"tokens": 0, "cost_cents": 0.0, "sessions": set()}
                        days[day_str]["tokens"] += total_tokens
                        days[day_str]["cost_cents"] += cost_cents
                        if session_id:
                            days[day_str]["sessions"].add(session_id)

                        if model not in models_agg:
                            models_agg[model] = {"tokens": 0, "cost_cents": 0.0, "sessions": set(), "last_active": None, "days": {}}
                        models_agg[model]["tokens"] += total_tokens
                        models_agg[model]["cost_cents"] += cost_cents
                        if session_id:
                            models_agg[model]["sessions"].add(session_id)
                        if models_agg[model]["last_active"] is None or day_str > models_agg[model]["last_active"]:
                            models_agg[model]["last_active"] = day_str
                        m_day = models_agg[model]["days"].setdefault(day_str, {"tokens": 0, "cost_cents": 0.0, "sessions": set()})
                        m_day["tokens"] += total_tokens
                        m_day["cost_cents"] += cost_cents
                        if session_id:
                            m_day["sessions"].add(session_id)

                        if project not in projects:
                            projects[project] = {"tokens": 0, "cost_cents": 0.0, "sessions": set(), "days": {}}
                        projects[project]["tokens"] += total_tokens
                        projects[project]["cost_cents"] += cost_cents
                        if session_id:
                            projects[project]["sessions"].add(session_id)
                        p_days = projects[project]["days"]
                        if day_str not in p_days:
                            p_days[day_str] = {"tokens": 0, "cost_cents": 0.0, "sessions": set()}
                        p_days[day_str]["tokens"] += total_tokens
                        p_days[day_str]["cost_cents"] += cost_cents
                        if session_id:
                            p_days[day_str]["sessions"].add(session_id)

            except (OSError, PermissionError):
                continue

    return {"days": days, "models": models_agg, "projects": projects, "home_users": home_users}


# ── counts only: what crosses from the host to the api ──────────────────────

def _n(sessions) -> int:
    return len(sessions) if isinstance(sessions, (set, frozenset)) else int(sessions)


def _day_counts(days: dict) -> dict:
    return {
        d: {"tokens": v["tokens"], "cost_cents": v["cost_cents"], "sessions": _n(v["sessions"])}
        for d, v in days.items()
    }


def scan_to_payload(scan: dict) -> dict:
    """Reduce a scan to counts. Session ids are dropped; every `sessions` is a
    number.

    Two project labels can be shown under one public name (PROJECT_LABELS, or
    the account name being trimmed), and a session that touched both must
    still count once. So instead of ids, `project_sessions` says how many
    sessions touched exactly each combination of labels: enough to count the
    sessions of any group of labels exactly.

    Costs stay unrounded floats and every dict keeps the scan's order, so the
    api's sums come out to the same last digit as a scan made in place.
    """
    membership: dict[str, list[str]] = {}
    for name, agg in scan["projects"].items():
        for sid in agg["sessions"]:
            membership.setdefault(sid, []).append(name)
    combos: dict[tuple, int] = {}
    for names in membership.values():
        combo = tuple(names)  # project order, so equal sets give equal tuples
        combos[combo] = combos.get(combo, 0) + 1

    return {
        "version": SCAN_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "home_users": sorted(scan["home_users"]),
        "days": _day_counts(scan["days"]),
        "models": {
            name: {
                "tokens": agg["tokens"],
                "cost_cents": agg["cost_cents"],
                "sessions": _n(agg["sessions"]),
                "last_active": agg["last_active"],
                "days": _day_counts(agg["days"]),
            }
            for name, agg in scan["models"].items()
        },
        "projects": {
            name: {
                "tokens": agg["tokens"],
                "cost_cents": agg["cost_cents"],
                "days": _day_counts(agg["days"]),
            }
            for name, agg in scan["projects"].items()
        },
        "project_sessions": [
            {"projects": list(combo), "sessions": count} for combo, count in combos.items()
        ],
    }


def empty_scan() -> dict:
    return {"days": {}, "models": {}, "projects": {}, "home_users": set()}


def payload_to_scan(payload: dict) -> dict:
    """Rebuild the shape `scan_jsonl` returns from a stored payload.

    Day and model session counts stay numbers (every reader accepts a number
    or a set). A project's sessions become a set of made-up tokens, one per
    counted session and shared between the labels that session touched, so the
    union over any group of labels has the size the real ids would give.
    """
    projects = {
        name: {
            "tokens": agg["tokens"],
            "cost_cents": agg["cost_cents"],
            "sessions": set(),
            "days": {d: dict(v) for d, v in agg["days"].items()},
        }
        for name, agg in payload["projects"].items()
    }
    for i, combo in enumerate(payload.get("project_sessions", [])):
        tokens = {(i, j) for j in range(combo["sessions"])}
        for name in combo["projects"]:
            if name in projects:
                projects[name]["sessions"] |= tokens

    return {
        "days": {d: dict(v) for d, v in payload["days"].items()},
        "models": {
            name: {
                "tokens": agg["tokens"],
                "cost_cents": agg["cost_cents"],
                "sessions": agg["sessions"],
                "last_active": agg["last_active"],
                "days": {d: dict(v) for d, v in agg["days"].items()},
            }
            for name, agg in payload["models"].items()
        },
        "projects": projects,
        "home_users": set(payload.get("home_users", [])),
    }


# ── the host job ─────────────────────────────────────────────────────────────

def _log(msg: str) -> None:
    print(f"[{datetime.now().isoformat(timespec='seconds')}] {msg}", flush=True)


def _load_env_file(path: str) -> None:
    """KEY=VALUE pairs from a dotenv file into os.environ; existing values win
    (same reader as scripts/deep-work-estimate.py)."""
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export "):]
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass


def main() -> int:
    import urllib.error
    import urllib.request

    for env_file in (os.environ.get("CLAUDE_USAGE_ENV_FILE"), os.path.expanduser("~/.config/deep-work.env")):
        if env_file:
            _load_env_file(env_file)

    key = os.environ.get("HEALTH_INGEST_API_KEY", "")
    if not key:
        _log("HEALTH_INGEST_API_KEY not set: nothing sent")
        return 1
    site_url = os.environ.get("SITE_URL", "https://nathanblatter.com").rstrip("/")
    home = Path.home()
    dirs_env = os.environ.get("CLAUDE_DATA_DIRS", f"{home}/.claude/projects,{home}/.claude-laptop/projects")
    data_dirs = [Path(p.strip()) for p in dirs_env.split(",") if p.strip()]
    tz = ZoneInfo(os.environ.get("TZ", "America/Denver"))

    missing = [str(d) for d in data_dirs if not d.exists()]
    if missing:
        _log(f"warning: not found, counted as empty: {', '.join(missing)}")
    scan = scan_jsonl(data_dirs, tz)
    if not scan["days"]:
        # An empty push would replace good numbers with nothing.
        _log("no usage found in any transcript folder: nothing sent")
        return 1

    payload = scan_to_payload(scan)
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{site_url}/api/v1/claude/usage",
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-api-key": key,
            # Cloudflare (error 1010) bans the default Python-urllib UA as a bot.
            "User-Agent": "claude-usage-push/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            _log(f"pushed {len(payload['days'])} days, {len(payload['projects'])} project labels, "
                 f"{len(body)} bytes -> HTTP {r.status}")
            return 0
    except urllib.error.HTTPError as e:
        _log(f"POST failed HTTP {e.code}: {e.read().decode(errors='ignore')[:300]}")
    except Exception as e:  # noqa: BLE001
        _log(f"POST failed: {e}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
