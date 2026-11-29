"""Page rendering and persistence across a fresh app instance."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from app.config import load_settings  # noqa: E402


def test_pages_render_for_full_build_phase(env):
    client = env["client"]
    client.post(
        "/sessions",
        data={
            "release_branch": "criss-a",
            "candidate_branch": "criss-b",
            "max_depth": "8",
        },
    )
    store = env["app"].extensions["build_filter_store"]
    sid = store.list()[0]["id"]
    for _ in range(6):
        client.post("/sessions/%s/fetch" % sid)
    page = client.get("/sessions/%s" % sid)
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "建议全量构建" in body
    assert "全量" in body
    assert "原因码" in body
    # Index renders the phase badge too.
    assert "建议全量构建" in client.get("/").get_data(as_text=True)


def test_status_partial_unavailable_route_is_404(env):
    assert env["client"].get("/sessions/" + "f" * 32 + "/status").status_code == 404


def test_session_survives_app_restart(env):
    client = env["client"]
    client.post(
        "/sessions",
        data={
            "release_branch": "main",
            "candidate_branch": "feature/api-tweak",
            "max_depth": "6",
        },
    )
    store = env["app"].extensions["build_filter_store"]
    sid = store.list()[0]["id"]
    for _ in range(4):
        client.post("/sessions/%s/fetch" % sid)
    before = store.get(sid)

    # New app object over the same DATA_DIR (simulates container restart).
    settings = load_settings(
        {
            "DATA_DIR": str(env["settings"].data_dir),
            "SAMPLE_REPO_PATH": str(env["settings"].sample_repo),
            "FETCH_STEP": "2",
            "DEFAULT_MAX_DEPTH": "10",
        }
    )
    app2 = create_app(settings)
    app2.config["TESTING"] = True
    store2 = app2.extensions["build_filter_store"]
    after = store2.get(sid)
    assert after["phase"] == before["phase"]
    assert after["analysis"]["base"] == before["analysis"]["base"]
    client2 = app2.test_client()
    page = client2.get("/sessions/%s" % sid)
    assert page.status_code == 200
    assert "已确认唯一合并基准" in page.get_data(as_text=True)
