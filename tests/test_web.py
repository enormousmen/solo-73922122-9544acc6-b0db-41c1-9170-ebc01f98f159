"""HTTP-level tests: page flow, pause/advance/resume, and validation."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.store import PHASE_FULL, PHASE_READY  # noqa: E402


def test_index_lists_seeded_branches(env):
    client = env["client"]
    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    for branch in ("main", "feature/api-tweak", "feature/deep", "criss-a"):
        assert branch in body


def test_full_http_flow_with_pause_and_advance(env):
    client = env["client"]
    resp = client.post(
        "/sessions",
        data={
            "release_branch": "main",
            "candidate_branch": "feature/api-tweak",
            "max_depth": "6",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    store = env["app"].extensions["build_filter_store"]
    session_id = store.list()[0]["id"]
    session_url = "/sessions/" + session_id

    detail = client.get(session_url).get_data(as_text=True)
    assert "两端提交" in detail
    assert "尚未拉取" in detail

    # One step, then pause.
    resp = client.post(session_url + "/fetch", follow_redirects=True)
    assert resp.status_code == 200
    resp = client.post(session_url + "/pause", follow_redirects=True)
    assert "已暂停拉取" in resp.get_data(as_text=True)

    # Advance the release branch while paused.
    resp = client.post(
        session_url + "/advance",
        data={
            "branch": "main",
            "file_path": "services/web/pause-test.txt",
            "content": "hello\n",
            "message": "advance in http test",
        },
        follow_redirects=True,
    )
    body = resp.get_data(as_text=True)
    assert "已在 main 上提交" in body
    assert "仍按记录提交计算" in body

    # Resume and finish.
    client.post(session_url + "/resume", follow_redirects=True)
    for _ in range(5):
        resp = client.post(session_url + "/fetch", follow_redirects=True)
        if "已确认唯一合并基准" in resp.get_data(as_text=True):
            break

    final = client.get(session_url).get_data(as_text=True)
    assert "构建清单" in final
    assert "已确认唯一合并基准" in final
    assert "<strong>api</strong>" in final
    assert "<strong>web</strong>" not in final.split("构建清单")[1][:600]

    # The cached analysis only used the pinned commit.
    store = env["app"].extensions["build_filter_store"]
    session_id = session_url.rsplit("/", 1)[1]
    stored = store.get(session_id)
    assert stored["phase"] == PHASE_READY
    assert stored["live_tips"]["main"] != stored["pinned"]["release"]
    # The merge base is the fork point, and the file added after pinning is
    # absent from the computed diff.
    paths = [
        p for c in stored["analysis"]["changes"] for p in (c["old_path"], c["new_path"]) if p
    ]
    assert "services/web/pause-test.txt" not in paths
    assert stored["analysis"]["base"] != stored["live_tips"]["main"]


def test_pause_then_advance_changes_live_tip_only(env):
    client = env["client"]
    client.post(
        "/sessions",
        data={
            "release_branch": "main",
            "candidate_branch": "feature/web-move",
            "max_depth": "6",
        },
    )
    store = env["app"].extensions["build_filter_store"]
    session = store.list()[0]
    sid = session["id"]
    client.post("/sessions/%s/pause" % sid)
    resp = client.post(
        "/sessions/%s/advance" % sid,
        data={
            "branch": "feature/web-move",
            "file_path": "services/api/added-later.py",
            "content": "later\n",
            "message": "advance candidate",
        },
        follow_redirects=True,
    )
    assert "已在 feature/web-move 上提交" in resp.get_data(as_text=True)

    client.post("/sessions/%s/resume" % sid)
    for _ in range(6):
        resp = client.post("/sessions/%s/fetch" % sid, follow_redirects=True)
        stored = store.get(sid)
        if stored["phase"] in (PHASE_READY, PHASE_FULL):
            break
    stored = store.get(sid)
    assert stored["phase"] == PHASE_READY
    # The file added after pinning must not appear in the change list.
    paths = [
        p for c in stored["analysis"]["changes"] for p in (c["old_path"], c["new_path"]) if p
    ]
    assert "services/api/added-later.py" not in paths
    # Cross-directory move still selects both images.
    names = sorted(i["name"] for i in stored["analysis"]["selection"]["images"])
    assert names == ["api", "web"]


def test_advance_before_pause_is_rejected(env):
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
    resp = client.post(
        "/sessions/%s/advance" % sid,
        data={
            "branch": "main",
            "file_path": "services/web/x.txt",
            "content": "x",
            "message": "x",
        },
        follow_redirects=True,
    )
    assert "请先暂停拉取" in resp.get_data(as_text=True)


def test_invalid_session_requests(env):
    client = env["client"]
    assert client.get("/sessions/" + "0" * 32).status_code == 404
    assert client.get("/sessions/not-a-session").status_code == 404
    resp = client.post(
        "/sessions",
        data={
            "release_branch": "main",
            "candidate_branch": "does-not-exist",
            "max_depth": "5",
        },
        follow_redirects=True,
    )
    assert "无法解析分支" in resp.get_data(as_text=True)
    resp = client.post(
        "/sessions",
        data={
            "release_branch": "main",
            "candidate_branch": "feature/api-tweak",
            "max_depth": "abc",
        },
        follow_redirects=True,
    )
    assert "必须是整数" in resp.get_data(as_text=True)
    resp = client.post(
        "/sessions",
        data={
            "release_branch": "main",
            "candidate_branch": "feature/api-tweak",
            "max_depth": "0",
        },
        follow_redirects=True,
    )
    assert "正整数" in resp.get_data(as_text=True)


def test_delete_session(env):
    client = env["client"]
    client.post(
        "/sessions",
        data={
            "release_branch": "main",
            "candidate_branch": "feature/api-tweak",
            "max_depth": "4",
        },
    )
    store = env["app"].extensions["build_filter_store"]
    sid = store.list()[0]["id"]
    assert store.cache_repo(sid).exists()
    resp = client.post("/sessions/%s/delete" % sid, follow_redirects=True)
    assert "已删除会话" in resp.get_data(as_text=True)
    assert not store.cache_repo(sid).exists()
    assert client.get("/sessions/%s" % sid).status_code == 404


def test_healthz(env):
    resp = env["client"].get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
