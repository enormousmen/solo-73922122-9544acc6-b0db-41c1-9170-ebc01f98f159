"""End-to-end tests for the pre-release manifest receipt workflow.

These exercise real git trees (ls-tree comparisons), the Flask HTTP surface,
the JSON API, atomic manifest persistence across an app restart, and the
interleaved-publish rule where a complete receipt overtakes a parked one.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from app.config import load_settings  # noqa: E402

from conftest import commit_files, publish_bare, run  # noqa: E402


def digest(seed: str) -> str:
    import hashlib

    return hashlib.sha256(seed.encode()).hexdigest()


def build_manifest_repo(work: Path) -> dict[str, str]:
    """Monorepo with api/web source dirs and shared/deploy common dirs.

    History::

        c0 ── c1 (main, api-only change)
         ├── cand-web    (web-only change off c0)
         └── cand-shared (common-dir change off c0)

    ``cand-base`` points at c0 itself: a receipt published there has exactly
    the c0 tree as its active version, which is the baseline for carry-over.
    """
    c0 = commit_files(
        work,
        {
            "services/api/a.py": "api v1\n",
            "services/web/w.js": "web v1\n",
            "shared/cfg.yaml": "common v1\n",
            "deploy/d.yaml": "deploy v1\n",
        },
        "c0 initial",
    )
    c1 = commit_files(work, {"services/api/a.py": "api v2\n"}, "c1 api change")
    run(work, "branch", "cand-base", c0)
    run(work, "checkout", "-q", "-b", "cand-web", c0)
    web_change = commit_files(
        work, {"services/web/w.js": "web v2\n"}, "candidate changes web only"
    )
    run(work, "checkout", "-q", "-b", "cand-shared", c0)
    shared_change = commit_files(
        work, {"shared/cfg.yaml": "common v2\n"}, "candidate changes shared"
    )
    run(work, "checkout", "-q", "main")
    return {"c0": c0, "c1": c1, "web": web_change, "shared": shared_change}


@pytest.fixture()
def manifest_env(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    shas = build_manifest_repo(work)
    bare = tmp_path / "sample.git"
    publish_bare(work, bare)

    settings = load_settings(
        {
            "DATA_DIR": str(tmp_path / "data"),
            "SAMPLE_REPO_PATH": str(bare),
            "FETCH_STEP": "5",
            "DEFAULT_MAX_DEPTH": "20",
            "FLASK_SECRET_KEY": "test",
        }
    )
    app = create_app(settings)
    app.config["TESTING"] = True
    return {
        "app": app,
        "client": app.test_client(),
        "settings": settings,
        "store": app.extensions["build_filter_store"],
        "shas": shas,
        "bare": bare,
        "tmp": tmp_path,
    }


def create_session(client, release, candidate, depth="20"):
    store = client.application.extensions["build_filter_store"]
    before = {s["id"] for s in store.list()}
    client.post(
        "/sessions",
        data={
            "release_branch": release,
            "candidate_branch": candidate,
            "max_depth": depth,
        },
    )
    new_ids = [s["id"] for s in store.list() if s["id"] not in before]
    assert len(new_ids) == 1
    return new_ids[0]


def form(commit, api="", web=""):
    return {"commit": commit, "digest_api": api, "digest_web": web}


# ---------------------------------------------------------------------------
# first release validation
# ---------------------------------------------------------------------------


def test_first_release_must_be_complete(manifest_env):
    client = manifest_env["client"]
    sid = create_session(client, "main", "cand-web")
    candidate = manifest_env["shas"]["web"]

    resp = client.post(
        "/sessions/%s/receipts" % sid,
        data=form(candidate, api=digest("api")),
        follow_redirects=True,
    )
    body = resp.get_data(as_text=True)
    assert "首发回执必须填齐" in body
    assert client.get("/api/manifest").get_json()["active"] is None

    # A complete receipt for the pinned candidate publishes.
    resp = client.post(
        "/sessions/%s/receipts" % sid,
        data=form(candidate, api=digest("api-1"), web=digest("web-1")),
        follow_redirects=True,
    )
    assert "发布成功" in resp.get_data(as_text=True)
    active = client.get("/api/manifest").get_json()["active"]
    assert active["commit"] == candidate
    assert active["serial"] == 1


def test_receipt_commit_must_equal_pinned_candidate(manifest_env):
    client = manifest_env["client"]
    sid = create_session(client, "main", "cand-web")
    wrong = manifest_env["shas"]["c1"]
    resp = client.post(
        "/sessions/%s/receipts" % sid,
        data=form(wrong, api=digest("a"), web=digest("b")),
        follow_redirects=True,
    )
    assert "只接收本会话固定候选提交" in resp.get_data(as_text=True)
    assert client.get("/api/manifest").get_json()["active"] is None


def test_malformed_digest_is_rejected(manifest_env):
    client = manifest_env["client"]
    sid = create_session(client, "main", "cand-web")
    candidate = manifest_env["shas"]["web"]
    resp = client.post(
        "/sessions/%s/receipts" % sid,
        data=form(candidate, api="nope", web=digest("b")),
        follow_redirects=True,
    )
    assert "64 位十六进制" in resp.get_data(as_text=True)


# ---------------------------------------------------------------------------
# carry-over against real git trees
# ---------------------------------------------------------------------------


def test_carry_over_succeeds_when_dirs_identical(manifest_env):
    """main only changed api; the missing web digest carries over from c0."""
    env = manifest_env
    client = env["client"]
    shas = env["shas"]

    # First publish from the c0-identical candidate.
    sid1 = create_session(client, "main", "cand-base")
    client.post(
        "/sessions/%s/receipts" % sid1,
        data=form(shas["c0"], api=digest("api-v1"), web=digest("web-v1")),
    )
    first = client.get("/api/manifest").get_json()["active"]
    assert first["serial"] == 1

    # The main candidate (c1) differs from the active c0 tree only in
    # services/api, so the missing web digest may be carried over.
    sid2 = create_session(client, "cand-base", "main")
    pinned = env["store"].get(sid2)["pinned"]["candidate"]
    assert pinned == shas["c1"]

    resp = client.post(
        "/sessions/%s/receipts" % sid2,
        data=form(pinned, api=digest("api-v2")),
        follow_redirects=True,
    )
    assert "目录比对中" in resp.get_data(as_text=True)
    view = client.get("/api/sessions/%s" % sid2).get_json()
    assert view["receipts"][-1]["state"] == "comparing"
    # Parked receipt must not change the active manifest.
    assert client.get("/api/manifest").get_json()["active"]["serial"] == 1

    resp = client.post(
        "/sessions/%s/receipts/0/recheck" % sid2,
        follow_redirects=True,
    )
    body = resp.get_data(as_text=True)
    assert "重判通过并已发布" in body
    active = client.get("/api/manifest").get_json()["active"]
    assert active["serial"] == 2
    assert active["commit"] == pinned
    assert active["digests"]["api"] == digest("api-v2")
    # Carried over from the previous active version (c0 tree's web digest).
    assert active["digests"]["web"] == digest("web-v1")
    assert active["carried_over"] == ["web"]


def test_carry_over_blocked_lists_rebuild_and_keeps_active(manifest_env):
    env = manifest_env
    client = env["client"]
    shas = env["shas"]

    sid1 = create_session(client, "main", "cand-web")
    client.post(
        "/sessions/%s/receipts" % sid1,
        data=form(shas["web"], api=digest("api-v1"), web=digest("web-v2")),
    )
    active_before = client.get("/api/manifest").get_json()["active"]

    # cand-shared touches a common directory: every missing image must rebuild.
    sid2 = create_session(client, "main", "cand-shared")
    pinned = env["store"].get(sid2)["pinned"]["candidate"]
    assert pinned == shas["shared"]
    client.post(
        "/sessions/%s/receipts" % sid2,
        data=form(pinned, api=digest("api-x")),
    )
    resp = client.post(
        "/sessions/%s/receipts/0/recheck" % sid2,
        follow_redirects=True,
    )
    body = resp.get_data(as_text=True)
    assert "需补建镜像" in body
    assert "web" in body
    receipt = client.get("/api/sessions/%s" % sid2).get_json()["receipts"][0]
    assert receipt["state"] == "blocked"
    rebuild = {item["name"]: item["changed_dirs"] for item in receipt["rebuild"]}
    assert "deploy" in rebuild["web"] or "shared" in rebuild["web"]

    # The active manifest stays exactly as it was.
    active_after = client.get("/api/manifest").get_json()["active"]
    assert active_after == active_before

    # Completing the missing digest then publishes a new version.
    resp = client.post(
        "/sessions/%s/receipts" % sid2,
        data=form(pinned, api=digest("api-x"), web=digest("web-x")),
        follow_redirects=True,
    )
    assert "发布成功" in resp.get_data(as_text=True)
    active = client.get("/api/manifest").get_json()["active"]
    assert active["serial"] == 2
    assert active["commit"] == pinned


def test_mode_change_counts_as_change(tmp_path):
    """A file mode flip with identical content must block carry-over."""
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    commit_files(
        work,
        {
            "services/api/a.py": "same\n",
            "services/web/w.js": "w\n",
            "shared/c": "c\n",
            "deploy/d": "d\n",
        },
        "base",
    )
    run(work, "branch", "cand")
    (work / "services/api/a.py").chmod(0o755)
    run(work, "add", "-A")
    run(work, "commit", "-q", "-m", "flip mode")
    publish_bare(work, tmp_path / "sample.git")

    settings = load_settings(
        {
            "DATA_DIR": str(tmp_path / "data"),
            "SAMPLE_REPO_PATH": str(tmp_path / "sample.git"),
        }
    )
    app = create_app(settings)
    app.config["TESTING"] = True
    client = app.test_client()
    store = app.extensions["build_filter_store"]

    base = run(work, "rev-parse", "main")
    # Publish a complete first version at the main tip (candidate side).
    sid = create_session(client, "cand", "main")
    active_commit = store.get(sid)["pinned"]["candidate"]
    client.post(
        "/sessions/%s/receipts" % sid,
        data=form(active_commit, api=digest("a"), web=digest("w")),
    )

    # Second session at cand: only the api file's mode flipped.
    sid2 = create_session(client, "main", "cand")
    cand = store.get(sid2)["pinned"]["candidate"]
    client.post("/sessions/%s/receipts" % sid2, data=form(cand, web=digest("w")))
    client.post("/sessions/%s/receipts/0/recheck" % sid2)
    receipt = client.get("/api/sessions/%s" % sid2).get_json()["receipts"][0]
    assert receipt["state"] == "blocked"
    assert receipt["rebuild"][0]["name"] == "api"
    assert "services/api" in receipt["rebuild"][0]["changed_dirs"]
    assert base  # documents the base tip used as the active version


# ---------------------------------------------------------------------------
# interleaved publishing
# ---------------------------------------------------------------------------


def test_interleaved_publish_complete_receipt_overtakes_parked(manifest_env):
    env = manifest_env
    client = env["client"]
    shas = env["shas"]

    # Version 1: complete receipt at the c0-identical candidate.
    s0 = create_session(client, "main", "cand-base")
    client.post(
        "/sessions/%s/receipts" % s0,
        data=form(shas["c0"], api=digest("api-v1"), web=digest("web-v1")),
    )

    # Session A parks a partial receipt for main (c1): only api changed, so the
    # missing web digest could carry over against the current version.
    s_a = create_session(client, "cand-base", "main")
    commit_a = env["store"].get(s_a)["pinned"]["candidate"]
    assert commit_a == shas["c1"]
    client.post(
        "/sessions/%s/receipts" % s_a,
        data=form(commit_a, api=digest("api-a")),
    )
    assert client.get("/api/manifest").get_json()["active"]["serial"] == 1

    # Session B publishes a complete receipt (common-dir change) while A is
    # still comparing.
    s_b = create_session(client, "main", "cand-shared")
    commit_b = env["store"].get(s_b)["pinned"]["candidate"]
    resp = client.post(
        "/sessions/%s/receipts" % s_b,
        data=form(commit_b, api=digest("api-b"), web=digest("web-b")),
        follow_redirects=True,
    )
    assert "发布成功" in resp.get_data(as_text=True)
    active = client.get("/api/manifest").get_json()["active"]
    assert active["serial"] == 2
    assert active["commit"] == commit_b

    # Re-checking A now uses the *then* effective version (B).  B changed the
    # common directory, so A's missing web image must be rebuilt; the active
    # manifest is preserved.
    resp = client.post(
        "/sessions/%s/receipts/0/recheck" % s_a,
        follow_redirects=True,
    )
    assert "需补建镜像" in resp.get_data(as_text=True)
    receipt_a = client.get("/api/sessions/%s" % s_a).get_json()["receipts"][0]
    assert receipt_a["state"] == "blocked"
    assert receipt_a["compared_against"] == commit_b
    assert client.get("/api/manifest").get_json()["active"]["serial"] == 2


def test_interleaved_recheck_against_newer_version_can_still_carry(manifest_env):
    """The parked receipt is re-judged against the version effective at recheck,
    and carry-over still succeeds when that newer version leaves the missing
    image's watched directories identical."""
    env = manifest_env
    client = env["client"]
    shas = env["shas"]

    # Version 1 at c0.
    s0 = create_session(client, "main", "cand-base")
    client.post(
        "/sessions/%s/receipts" % s0,
        data=form(shas["c0"], api=digest("api-v1"), web=digest("web-v1")),
    )

    # A parks with the web digest missing; its candidate main (c1) changes api
    # only, so services/web and the common dirs stay equal to c0.
    s_a = create_session(client, "cand-base", "main")
    commit_a = env["store"].get(s_a)["pinned"]["candidate"]
    client.post(
        "/sessions/%s/receipts" % s_a,
        data=form(commit_a, api=digest("api-a")),
    )

    # B overtakes with the web-only candidate, publishing a complete receipt.
    s_b = create_session(client, "main", "cand-web")
    commit_b = env["store"].get(s_b)["pinned"]["candidate"]
    assert commit_b == shas["web"]
    client.post(
        "/sessions/%s/receipts" % s_b,
        data=form(commit_b, api=digest("api-b1"), web=digest("web-b1")),
    )
    assert client.get("/api/manifest").get_json()["active"]["serial"] == 2

    # Re-judged against B: A's missing image is web; services/web differs
    # between B and A, so this must be blocked rather than silently carried.
    client.post("/sessions/%s/receipts/0/recheck" % s_a, follow_redirects=True)
    receipt = client.get("/api/sessions/%s" % s_a).get_json()["receipts"][0]
    assert receipt["state"] == "blocked"
    assert receipt["compared_against"] == commit_b
    assert receipt["rebuild"][0]["name"] == "web"

    # Now the operator completes the missing digest and A publishes as v3.
    resp = client.post(
        "/sessions/%s/receipts" % s_a,
        data=form(commit_a, api=digest("api-a"), web=digest("web-a2")),
        follow_redirects=True,
    )
    assert "发布成功" in resp.get_data(as_text=True)
    active = client.get("/api/manifest").get_json()["active"]
    assert active["serial"] == 3
    assert active["commit"] == commit_a
    assert active["digests"] == {"api": digest("api-a"), "web": digest("web-a2")}


def test_carry_over_against_newer_identical_version(manifest_env):
    """A parked receipt is re-judged against the version that is effective
    *then*.  If the overtaking version leaves the missing image's source and
    the common directories identical, that newer version's digest is carried."""
    env = manifest_env
    client = env["client"]
    shas = env["shas"]

    # Version 1 at c0.
    s0 = create_session(client, "main", "cand-base")
    client.post(
        "/sessions/%s/receipts" % s0,
        data=form(shas["c0"], api=digest("api-v1"), web=digest("web-v1")),
    )

    # A parks with the api digest missing while targeting cand-web (web-only
    # change off c0): its services/api and the common dirs equal c0.
    s_a = create_session(client, "main", "cand-web")
    commit_a = env["store"].get(s_a)["pinned"]["candidate"]
    client.post(
        "/sessions/%s/receipts" % s_a,
        data=form(commit_a, web=digest("web-a")),
    )

    # B overtakes with another web-only receipt whose api tree also equals c0.
    # Build it on the sample repo so both api and the common dirs stay put.
    s_b = create_session(client, "main", "cand-web")
    commit_b = env["store"].get(s_b)["pinned"]["candidate"]
    assert commit_b == commit_a  # same pinned candidate, full receipt
    client.post(
        "/sessions/%s/receipts" % s_b,
        data=form(commit_b, api=digest("api-b"), web=digest("web-b")),
    )
    active_b = client.get("/api/manifest").get_json()["active"]
    assert active_b["serial"] == 2

    # Re-checking A against the now-effective B: the missing image is api, and
    # services/api + common dirs are identical between B's commit and A's.
    resp = client.post(
        "/sessions/%s/receipts/0/recheck" % s_a,
        follow_redirects=True,
    )
    assert "重判通过并已发布" in resp.get_data(as_text=True)
    active = client.get("/api/manifest").get_json()["active"]
    assert active["serial"] == 3
    assert active["commit"] == commit_a
    # api digest is carried from the *then* active version B, not version 1.
    assert active["digests"]["api"] == digest("api-b")
    assert active["digests"]["web"] == digest("web-a")
    assert active["carried_over"] == ["api"]


# ---------------------------------------------------------------------------
# persistence and page rendering
# ---------------------------------------------------------------------------


def test_manifest_survives_app_restart(manifest_env):
    env = manifest_env
    client = env["client"]
    shas = env["shas"]
    sid = create_session(client, "main", "cand-web")
    client.post(
        "/sessions/%s/receipts" % sid,
        data=form(shas["web"], api=digest("api-v1"), web=digest("web-v2")),
    )
    before = client.get("/api/manifest").get_json()["active"]

    settings2 = load_settings(
        {
            "DATA_DIR": str(env["settings"].data_dir),
            "SAMPLE_REPO_PATH": str(env["settings"].sample_repo),
        }
    )
    app2 = create_app(settings2)
    app2.config["TESTING"] = True
    client2 = app2.test_client()

    after = client2.get("/api/manifest").get_json()["active"]
    assert after == before
    page = client2.get("/sessions/%s" % sid).get_data(as_text=True)
    assert "当前生效版本" in page
    assert shas["web"] in page
    assert digest("web-v2") in page
    # Index page also renders the active version.
    assert "当前生效预发清单" in client2.get("/").get_data(as_text=True)


def test_session_page_renders_receipt_panel(manifest_env):
    client = manifest_env["client"]
    sid = create_session(client, "main", "cand-web")
    body = client.get("/sessions/%s" % sid).get_data(as_text=True)
    assert "预发镜像清单与构建回执" in body
    assert "提交构建回执" in body
    assert 'name="digest_api"' in body and 'name="digest_web"' in body


def test_unknown_receipt_route_is_404(manifest_env):
    client = manifest_env["client"]
    assert client.post("/sessions/" + "0" * 32 + "/receipts", data={}).status_code == 404
