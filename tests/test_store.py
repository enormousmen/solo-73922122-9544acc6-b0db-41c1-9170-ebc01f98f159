"""Integration tests against real git repositories."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_settings  # noqa: E402
from app.store import PHASE_FULL, PHASE_READY, Store  # noqa: E402

from conftest import commit_files, publish_bare, run  # noqa: E402


def make_store(tmp_path, step=2, default_depth=20, repo=None):
    settings = load_settings(
        {
            "DATA_DIR": str(tmp_path / "data"),
            "SAMPLE_REPO_PATH": str(repo or (tmp_path / "sample.git")),
            "FETCH_STEP": str(step),
            "DEFAULT_MAX_DEPTH": str(default_depth),
        }
    )
    return Store(settings), settings


def drain(store, session_id, limit=200):
    session = store.get(session_id)
    while session["phase"] not in (PHASE_READY, PHASE_FULL) and session["depth"] < session["max_depth"]:
        session = store.fetch_step(session_id)
    return session


def build_monorepo(work: Path):
    """main (4 commits) and feature forked at the second commit."""
    c0 = commit_files(
        work,
        {
            "services/api/a.py": "a0\n",
            "services/api/old.py": "old\n",
            "services/web/w.js": "w0\n",
            "shared/cfg.yml": "x\n",
            "deploy/d.yml": "d0\n",
        },
        "c0",
    )
    c1 = commit_files(work, {"services/api/a.py": "a1\n"}, "c1")
    c2 = commit_files(work, {"services/web/w.js": "w1\n"}, "c2")
    c3 = commit_files(work, {"shared/cfg.yml": "y\n"}, "c3")
    run(work, "checkout", "-q", "-b", "feature/api", c1)
    commit_files(work, {"services/api/a.py": "a2\n"}, "feature api")
    run(work, "checkout", "-q", "main")
    run(work, "checkout", "-q", "-b", "feature/move", c1)
    commit_files(
        work,
        {
            "services/api/old.py": None,
            "services/web/old.py": "old\n",
        },
        "feature move",
    )
    run(work, "checkout", "-q", "main")
    return {"c0": c0, "c1": c1, "c2": c2, "c3": c3}


def test_single_image_selection(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    shas = build_monorepo(work)
    publish_bare(work, tmp_path / "sample.git")

    store, _ = make_store(tmp_path)
    session = store.create_session("main", "feature/api", 20)
    assert session["pinned"]["release"] == shas["c3"]
    session = drain(store, session["id"])
    assert session["phase"] == PHASE_READY
    selection = session["analysis"]["selection"]
    assert [i["name"] for i in selection["images"]] == ["api"]
    assert selection["mode"] == "filtered"


def test_cross_directory_move_selects_both(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    build_monorepo(work)
    publish_bare(work, tmp_path / "sample.git")

    store, _ = make_store(tmp_path)
    session = drain(store, store.create_session("main", "feature/move", 20)["id"])
    assert session["phase"] == PHASE_READY
    selection = session["analysis"]["selection"]
    assert sorted(i["name"] for i in selection["images"]) == ["api", "web"]
    rename = next(c for c in session["analysis"]["changes"] if c["status"].startswith("R"))
    assert rename["old_path"] == "services/api/old.py"
    assert rename["new_path"] == "services/web/old.py"


def test_common_change_forces_full(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    shas = build_monorepo(work)
    publish_bare(work, tmp_path / "sample.git")

    store, _ = make_store(tmp_path)
    # Compare an older release tip (c1) with main: common dir changed.
    session = drain(store, store.create_session("main", "feature/api", 20)["id"])
    assert session["phase"] == PHASE_READY
    assert session["analysis"]["selection"]["mode"] == "filtered"

    # Now release tip c1 against a candidate based on c1 that touches shared.
    run(work, "checkout", "-q", "-b", "feature/shared", shas["c1"])
    commit_files(work, {"shared/cfg.yml": "z\n"}, "feature shared")
    run(work, "checkout", "-q", "main")
    publish_bare(work, tmp_path / "sample.git")
    session = drain(store, store.create_session("feature/api", "feature/shared", 20)["id"])
    assert session["phase"] == PHASE_READY
    selection = session["analysis"]["selection"]
    assert selection["mode"] in ("common", "full")
    # feature/api branched at c1, feature/shared branched at c1, so the base is
    # c1; only shared changed => common => both images.
    assert selection["mode"] == "common"
    assert sorted(i["name"] for i in selection["images"]) == ["api", "web"]


def test_multiple_merge_bases_recommends_full(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    root = commit_files(work, {"services/api/a.py": "a\n"}, "root")
    run(work, "branch", "x", root)
    run(work, "branch", "y", root)
    run(work, "checkout", "-q", "x")
    a = commit_files(work, {"services/api/x.py": "x\n"}, "x side")
    run(work, "checkout", "-q", "y")
    commit_files(work, {"services/web/y.py": "y\n"}, "y side")
    run(work, "checkout", "-q", "x")
    run(work, "merge", "-q", "--no-ff", "-m", "m1", "y")
    run(work, "checkout", "-q", "y")
    run(work, "merge", "-q", "--no-ff", "-m", "m2", a)
    run(work, "checkout", "-q", "main")
    publish_bare(work, tmp_path / "sample.git")

    store, _ = make_store(tmp_path)
    session = drain(store, store.create_session("x", "y", 20)["id"])
    assert session["phase"] == PHASE_FULL
    assert session["analysis"]["reason_code"] == "multiple-bases"
    assert len(session["analysis"]["bases"]) == 2
    assert session["analysis"]["selection"]["mode"] == "full"
    assert sorted(i["name"] for i in session["analysis"]["selection"]["images"]) == [
        "api",
        "web",
    ]


def test_missing_base_recommends_full(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    commit_files(work, {"services/api/a.py": "a\n"}, "root")
    run(work, "checkout", "-q", "--orphan", "other")
    run(work, "rm", "-r", "-q", "--cached", ".")
    for child in work.iterdir():
        if child.name != ".git":
            if child.is_dir():
                import shutil

                shutil.rmtree(child)
            else:
                child.unlink()
    commit_files(work, {"services/web/w.js": "w\n"}, "orphan root")
    run(work, "checkout", "-q", "main")
    publish_bare(work, tmp_path / "sample.git")

    store, _ = make_store(tmp_path)
    session = drain(store, store.create_session("main", "other", 20)["id"])
    assert session["phase"] == PHASE_FULL
    assert session["analysis"]["reason_code"] == "no-base"
    assert session["analysis"]["selection"]["mode"] == "full"


def test_shallow_limit_hides_base_then_deepening_confirms(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    c0 = commit_files(work, {"services/api/a.py": "0\n"}, "c0")
    run(work, "checkout", "-q", "-b", "deep", c0)
    for i in range(1, 13):
        commit_files(work, {"services/web/w.js": "%d\n" % i}, "deep %d" % i)
    run(work, "checkout", "-q", "main")
    for i in range(1, 7):
        commit_files(work, {"services/api/a.py": "%d\n" % i}, "main %d" % i)
    publish_bare(work, tmp_path / "sample.git")

    store, _ = make_store(tmp_path, step=2)
    shallow = drain(store, store.create_session("main", "deep", 4)["id"])
    assert shallow["phase"] == PHASE_FULL
    assert shallow["analysis"]["reason_code"] == "shallow-limited"
    assert shallow["analysis"]["selection"]["mode"] == "full"

    deep = drain(store, store.create_session("main", "deep", 20)["id"])
    assert deep["phase"] == PHASE_READY
    assert deep["analysis"]["base"]
    # Base is c0 => only web changed on the candidate side.
    assert [i["name"] for i in deep["analysis"]["selection"]["images"]] == ["web"]


def test_boundary_outside_base_recommends_full(tmp_path):
    """A truncated side branch merged above the base makes the base untrusted.

    Release tip M merges branch A1 (stemming from base B) with a long side
    branch S1->S2.  At depth 3 the candidate path stops at B, while the side
    branch stops at S1 (a descendant of B).  S1's cut-off ancestry is not under
    B, so deeper commits could hide a second merge base: the base must not be
    confirmed at the limit, but a deeper fetch resolves it.
    """
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    commit_files(work, {"services/api/a.py": "0\n"}, "r0")
    b = commit_files(work, {"services/api/a.py": "b\n"}, "base B")
    # Candidate: B -> C1 -> C2.
    run(work, "checkout", "-q", "-b", "cand", b)
    commit_files(work, {"services/web/w.js": "c1\n"}, "c1")
    commit_files(work, {"services/web/w.js": "c2\n"}, "c2")
    # Release: B -> A1, plus side branch B -> S1 -> S2; merge both.
    run(work, "checkout", "-q", "-b", "a1", b)
    commit_files(work, {"services/api/a.py": "a1\n"}, "a1")
    run(work, "checkout", "-q", "-b", "side", b)
    commit_files(work, {"services/web/side.js": "s1\n"}, "s1")
    commit_files(work, {"services/web/side.js": "s2\n"}, "s2")
    run(work, "checkout", "-q", "a1")
    run(work, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    # a1 is now the release tip; publish it as the release branch name.
    run(work, "branch", "-f", "main", "a1")
    run(work, "checkout", "-q", "main")
    publish_bare(work, tmp_path / "sample.git")

    # Depth 3: base B is found, but boundary S1 is above it.
    store, _ = make_store(tmp_path, step=3)
    session = drain(store, store.create_session("main", "cand", 3)["id"])
    assert session["phase"] == PHASE_FULL
    assert session["analysis"]["reason_code"] == "shallow-limited"
    assert session["analysis"]["bases"] == [b]
    assert session["analysis"]["selection"]["mode"] == "full"

    # Deeper fetch resolves the truncation and the base is confirmed.
    store2, _ = make_store(tmp_path / "deep", step=8, repo=tmp_path / "sample.git")
    session2 = drain(store2, store2.create_session("main", "cand", 8)["id"])
    assert session2["phase"] == PHASE_READY
    assert session2["analysis"]["base"] == b
    # Candidate only changed services/web relative to B.
    assert [i["name"] for i in session2["analysis"]["selection"]["images"]] == ["web"]


def test_fetch_only_uses_pinned_commits_after_branch_advance(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    commit_files(work, {"services/api/a.py": "0\n"}, "c0")
    c1 = commit_files(work, {"services/api/a.py": "1\n"}, "c1")
    # Candidate forks from the release tip, then changes web.
    run(work, "checkout", "-q", "-b", "cand", c1)
    commit_files(work, {"services/web/w.js": "1\n"}, "cand web")
    run(work, "checkout", "-q", "main")
    publish_bare(work, tmp_path / "sample.git")

    store, settings = make_store(tmp_path, step=1)
    session = store.create_session("main", "cand", 20)
    pinned_release = session["pinned"]["release"]
    assert pinned_release == c1

    store.pause(session["id"])
    # Advance the release branch while paused.
    advance = store.advance_sample_branch(
        session["id"],
        "main",
        "services/api/new.py",
        "new\n",
        "advance during pause",
    )
    assert advance["advance"]["new_sha"] != pinned_release
    # The commit was written into the bare sample repository itself.
    bare = tmp_path / "sample.git"
    new_tip = run(bare, "rev-parse", "refs/heads/main")
    assert new_tip == advance["advance"]["new_sha"]

    store.resume(session["id"])
    session = drain(store, session["id"])
    # Still computed from the pinned commit, not the new tip.
    assert session["pinned"]["release"] == pinned_release
    assert session["live_tips"]["main"] == new_tip
    assert session["phase"] == PHASE_READY
    assert session["analysis"]["base"] == pinned_release
    selection = session["analysis"]["selection"]
    # Base is the pinned c1; only web changed on the candidate side.
    assert [i["name"] for i in selection["images"]] == ["web"]
    assert all(
        "services/api/new.py" not in c["new_path"]
        for c in session["analysis"]["changes"]
    )


def test_advance_requires_pause(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    c0 = commit_files(work, {"services/api/a.py": "0\n"}, "c0")
    run(work, "branch", "cand", c0)
    publish_bare(work, tmp_path / "sample.git")

    store, _ = make_store(tmp_path)
    session = store.create_session("main", "cand", 20)
    from app.store import SessionError

    with pytest.raises(SessionError):
        store.advance_sample_branch(
            session["id"], "main", "services/api/x.py", "x\n", "nope"
        )
    store.pause(session["id"])
    with pytest.raises(SessionError):
        store.advance_sample_branch(
            session["id"], "feature/not-in-session", "x", "x", "nope"
        )
    with pytest.raises(SessionError):
        store.advance_sample_branch(
            session["id"], "main", "../escape.py", "x", "nope"
        )


def test_fetch_failure_does_not_advance_depth(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    c0 = commit_files(work, {"services/api/a.py": "0\n"}, "c0")
    run(work, "branch", "cand", c0)
    publish_bare(work, tmp_path / "sample.git")

    store, _ = make_store(tmp_path)
    session = store.create_session("main", "cand", 20)
    # Break the repo URL after pinning.
    broken = store.get(session["id"])
    broken["repo_url"] = (tmp_path / "nope.git").as_uri()
    store.save(broken)

    from app.store import SessionError

    with pytest.raises(SessionError):
        store.fetch_step(session["id"])
    after = store.get(session["id"])
    assert after["depth"] == 0
    assert after["fetch"]["release"]["ok"] is False


def test_second_session_is_isolated(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    c0 = commit_files(work, {"services/api/a.py": "0\n"}, "c0")
    run(work, "branch", "one", c0)
    run(work, "branch", "two", c0)
    commit_files(work, {"services/api/a.py": "1\n"}, "main2")
    publish_bare(work, tmp_path / "sample.git")

    store, _ = make_store(tmp_path)
    s1 = store.create_session("main", "one", 20)
    s2 = store.create_session("main", "two", 20)
    assert s1["id"] != s2["id"]
    assert s1["pinned"] == s2["pinned"]
    drain(store, s1["id"])
    assert store.get(s2["id"])["depth"] == 0
    assert store.get(s2["id"])["phase"] != PHASE_READY
