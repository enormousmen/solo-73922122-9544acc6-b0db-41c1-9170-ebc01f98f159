"""Unit tests for receipt validation and the tree-based carry-over rule."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import releases  # noqa: E402
from app.gitops import (  # noqa: E402
    TreeEntry,
    directories_identical,
    directory_snapshot,
)
from app.releases import (  # noqa: E402
    ReceiptError,
    build_receipt,
    manifest_from_receipt,
    normalize_commit,
    normalize_digest,
    parse_receipt_form,
    recheck_receipt,
)

IMAGES = [
    {"name": "api", "dirs": ["services/api"], "description": ""},
    {"name": "web", "dirs": ["services/web"], "description": ""},
]
COMMON = ["shared", "deploy"]

D1 = "a" * 40
D2 = "b" * 40
H_API = "1" * 64
H_WEB = "2" * 64


def entry(mode, kind, oid, path):
    return TreeEntry(mode=mode, kind=kind, oid=oid, path=path)


TREE_A = [
    entry("100644", "blob", "aaa1", "services/api/main.py"),
    entry("100755", "blob", "aaa2", "services/api/run.sh"),
    entry("100644", "blob", "bbb1", "services/web/app.js"),
    entry("100644", "blob", "ccc1", "shared/config.yaml"),
    entry("100644", "blob", "ddd1", "deploy/k8s.yaml"),
]


def test_normalize_digest_accepts_bare_and_prefixed():
    assert normalize_digest(" " + H_API.upper() + " ") == H_API
    assert normalize_digest("sha256:" + H_WEB) == H_WEB
    assert normalize_digest("") == ""


def test_normalize_digest_rejects_garbage():
    with pytest.raises(ReceiptError):
        normalize_digest("not-a-hash")
    with pytest.raises(ReceiptError):
        normalize_digest("sha256:" + "z" * 64)


def test_normalize_commit_requires_full_sha():
    assert normalize_commit(D1.upper()) == D1
    with pytest.raises(ReceiptError):
        normalize_commit(D1[:10])
    with pytest.raises(ReceiptError):
        normalize_commit("x" * 40)


def test_parse_form_keeps_missing_as_empty():
    form = {"commit": D1, "digest_api": "sha256:" + H_API, "digest_web": "  "}
    commit, digests = parse_receipt_form(form, ["api", "web"])
    assert commit == D1
    assert digests == {"api": H_API, "web": ""}


# ---------------------------------------------------------------------------
# directory snapshot identity: addition, deletion, content and mode changes
# ---------------------------------------------------------------------------


def test_snapshot_identical_trees():
    assert directories_identical(TREE_A, list(TREE_A),
                                 ["services/api", "services/web", "shared", "deploy"])


def test_content_change_is_detected():
    tree_b = list(TREE_A)
    tree_b[0] = entry("100644", "blob", "aaaa-changed", "services/api/main.py")
    assert not directories_identical(TREE_A, tree_b, ["services/api"])
    # The untouched web directory still compares equal on its own.
    assert directories_identical(TREE_A, tree_b, ["services/web"])


def test_mode_change_is_detected():
    tree_b = list(TREE_A)
    tree_b[1] = entry("100644", "blob", "aaa2", "services/api/run.sh")
    snap_a = directory_snapshot(TREE_A, "services/api")
    snap_b = directory_snapshot(tree_b, "services/api")
    assert snap_a != snap_b


def test_added_and_removed_files_are_detected():
    added = TREE_A + [entry("100644", "blob", "new1", "services/api/new.py")]
    assert not directories_identical(TREE_A, added, ["services/api"])
    removed = TREE_A[1:]
    assert not directories_identical(TREE_A, removed, ["services/api"])


def test_common_directory_change_is_seen():
    tree_b = list(TREE_A)
    tree_b[3] = entry("100644", "blob", "ccc2", "shared/config.yaml")
    assert not directories_identical(TREE_A, tree_b, ["shared"])


def test_submodule_gitlink_is_ignored():
    tree_b = TREE_A + [entry("160000", "commit", "feed", "services/api/vendor")]
    # gitlink entries do not participate in the blob-based identity rule.
    assert directories_identical(TREE_A, tree_b, ["services/api"])


def test_prefix_boundary_does_not_false_match():
    tree = [entry("100644", "blob", "x", "services/api-v2/other.py")]
    assert directory_snapshot(tree, "services/api") == {}


# ---------------------------------------------------------------------------
# receipt state machine (repo access is monkeypatched for the pure parts)
# ---------------------------------------------------------------------------


class FakeRepo:
    """Stand-in for the sample repo; trees are built per test via a callback."""

    def __init__(self, trees):
        self.trees = trees

    def ls(self, commit):
        return self.trees[commit]


@pytest.fixture()
def patched_carry(monkeypatch, fake_trees):
    monkeypatch.setattr(
        releases.gitops,
        "ls_tree_entries",
        lambda repo, commit: repo.ls(commit),
    )
    monkeypatch.setattr(
        releases.gitops,
        "directory_snapshot",
        lambda entries, directory: {
            e.path: (e.mode, e.oid)
            for e in entries
            if e.kind == "blob"
            and (e.path == directory or e.path.startswith(directory + "/"))
        },
    )
    return fake_trees


@pytest.fixture()
def fake_trees():
    # Active commit D1 and candidate D2 share identical trees by default.
    return FakeRepo({D1: list(TREE_A), D2: list(TREE_A)})


def _full_digests():
    return {"api": H_API, "web": H_WEB}


def test_first_release_requires_complete_set(patched_carry):
    record = build_receipt(
        session_id="s",
        pinned_candidate=D1,
        submitted_commit=D1,
        submitted_digests={"api": H_API, "web": ""},
        images=IMAGES,
        common_paths=COMMON,
        active=None,
        repo_path=patched_carry,
    )
    assert record["state"] == "rejected"
    assert "首发" in record["detail"]


def test_commit_must_match_pinned_candidate(patched_carry):
    with pytest.raises(ReceiptError):
        build_receipt(
            session_id="s",
            pinned_candidate=D1,
            submitted_commit=D2,
            submitted_digests=_full_digests(),
            images=IMAGES,
            common_paths=COMMON,
            active=None,
            repo_path=patched_carry,
        )


def test_complete_receipt_publishes_and_binds_commit(patched_carry):
    record = build_receipt(
        session_id="s",
        pinned_candidate=D1,
        submitted_commit=D1,
        submitted_digests=_full_digests(),
        images=IMAGES,
        common_paths=COMMON,
        active=None,
        repo_path=patched_carry,
    )
    assert record["state"] == "complete"
    manifest = manifest_from_receipt(
        record, images=IMAGES, source_session_id="s", now="now", previous=None
    )
    assert manifest["commit"] == D1
    assert manifest["digests"] == _full_digests()
    assert manifest["serial"] == 1


def test_partial_receipt_parks_for_comparison(patched_carry):
    active = {"serial": 1, "commit": D1, "digests": _full_digests()}
    record = build_receipt(
        session_id="s",
        pinned_candidate=D2,
        submitted_commit=D2,
        submitted_digests={"api": H_API, "web": ""},
        images=IMAGES,
        common_paths=COMMON,
        active=active,
        repo_path=patched_carry,
    )
    assert record["state"] == "comparing"
    assert record["missing"] == ["web"]


def test_recheck_carries_over_when_trees_identical(patched_carry):
    active = {"serial": 1, "commit": D1, "digests": _full_digests()}
    parked = {
        "session_id": "s",
        "commit": D2,
        "digests": {"api": H_API, "web": ""},
        "provided": ["api"],
        "missing": ["web"],
        "state": "comparing",
        "detail": "",
        "rebuild": [],
        "compared_against": None,
        "carried_over": [],
    }
    updated = recheck_receipt(
        parked,
        active=active,
        images=IMAGES,
        common_paths=COMMON,
        repo_path=patched_carry,
    )
    assert updated["state"] == "published"
    assert updated["digests"]["web"] == H_WEB
    assert updated["carried_over"] == ["web"]
    manifest = manifest_from_receipt(
        updated, images=IMAGES, source_session_id="s", now="now", previous=active
    )
    assert manifest["serial"] == 2
    assert manifest["commit"] == D2


def test_recheck_blocks_when_source_directory_changed(patched_carry):
    active = {"serial": 1, "commit": D1, "digests": _full_digests()}
    # Candidate changes services/web content.
    patched_carry.trees[D2] = [
        entry("100644", "blob", "bbb2", "services/web/app.js"),
        entry("100644", "blob", "ccc1", "shared/config.yaml"),
        entry("100644", "blob", "ddd1", "deploy/k8s.yaml"),
        entry("100644", "blob", "aaa1", "services/api/main.py"),
        entry("100755", "blob", "aaa2", "services/api/run.sh"),
    ]
    parked = {
        "session_id": "s",
        "commit": D2,
        "digests": {"api": H_API, "web": ""},
        "provided": ["api"],
        "missing": ["web"],
        "state": "comparing",
        "detail": "",
        "rebuild": [],
        "compared_against": None,
        "carried_over": [],
    }
    updated = recheck_receipt(
        parked,
        active=active,
        images=IMAGES,
        common_paths=COMMON,
        repo_path=patched_carry,
    )
    assert updated["state"] == "blocked"
    assert updated["rebuild"][0]["name"] == "web"
    assert "services/web" in updated["rebuild"][0]["changed_dirs"]


def test_common_dir_change_blocks_every_missing_image(patched_carry):
    active = {"serial": 1, "commit": D1, "digests": _full_digests()}
    patched_carry.trees[D2] = [
        entry("100644", "blob", e.oid, e.path) if e.path != "deploy/k8s.yaml"
        else entry("100644", "blob", "ddd2", "deploy/k8s.yaml")
        for e in TREE_A
    ]
    parked = {
        "session_id": "s",
        "commit": D2,
        "digests": {"api": "", "web": ""},
        "provided": [],
        "missing": ["api", "web"],
        "state": "comparing",
        "detail": "",
        "rebuild": [],
        "compared_against": None,
        "carried_over": [],
    }
    updated = recheck_receipt(
        parked,
        active=active,
        images=IMAGES,
        common_paths=COMMON,
        repo_path=patched_carry,
    )
    assert updated["state"] == "blocked"
    assert sorted(item["name"] for item in updated["rebuild"]) == ["api", "web"]
    for item in updated["rebuild"]:
        assert "deploy" in item["changed_dirs"]


def test_recheck_without_active_manifest_rejects(patched_carry):
    parked = {
        "session_id": "s",
        "commit": D2,
        "digests": {"api": H_API, "web": ""},
        "provided": ["api"],
        "missing": ["web"],
        "state": "comparing",
        "detail": "",
        "rebuild": [],
        "compared_against": None,
        "carried_over": [],
    }
    updated = recheck_receipt(
        parked, active=None, images=IMAGES, common_paths=COMMON,
        repo_path=patched_carry,
    )
    assert updated["state"] == "rejected"
