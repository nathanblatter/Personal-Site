"""APP_ROLE=site: the load-balanced public-site servers mount no personal routes."""
import json
import os
import subprocess
import sys
import textwrap

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Runs in a fresh interpreter because APP_ROLE is read when app.main is imported.
PROBE = textwrap.dedent(
    """
    import json
    from app import main
    from app.routers import (claude_usage, food, home, journal, kpi, projects, solar,
                             spiritual, status, timelock)
    included = {id(r.include_context.included_router) for r in main.app.routes
                if hasattr(r, "include_context")}
    named = {
        "kpi": kpi.router, "health_ingest": kpi.health_ingest_router,
        "church_link": kpi.church_link_router, "weight_link": kpi.weight_link_router,
        "food": food.router, "spiritual": spiritual.router, "timelock": timelock.router,
        "journal": journal.router, "claude_usage": claude_usage.router, "solar": solar.router,
        "status": status.router, "projects": projects.router, "home": home.router,
    }
    print(json.dumps({"site_only": main.SITE_ONLY,
                      "mounted": sorted(k for k, r in named.items() if id(r) in included)}))
    """
)

PERSONAL = {"kpi", "health_ingest", "church_link", "weight_link", "food", "spiritual",
            "timelock", "journal", "claude_usage", "solar"}
SITE = {"status", "projects", "home"}  # status carries the health check the edge proxy probes


def _probe(role: str | None) -> dict:
    env = dict(os.environ)
    env.pop("APP_ROLE", None)
    if role:
        env["APP_ROLE"] = role
    out = subprocess.run(
        [sys.executable, "-c", PROBE], cwd=BACKEND, env=env, capture_output=True, text=True, check=True
    ).stdout
    return json.loads(out.strip().splitlines()[-1])


def test_default_role_mounts_everything():
    got = _probe(None)
    assert got["site_only"] is False
    assert set(got["mounted"]) == PERSONAL | SITE


def test_site_role_mounts_no_personal_routes():
    got = _probe("site")
    assert got["site_only"] is True
    assert set(got["mounted"]) == SITE
