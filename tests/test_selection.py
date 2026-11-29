"""Unit tests for diff parsing and image selection."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.gitops import parse_name_status_z, select_builds  # noqa: E402

IMAGES = [
    {"name": "api", "dirs": ["services/api"], "description": ""},
    {"name": "web", "dirs": ["services/web"], "description": ""},
]
COMMON = ["shared", "deploy"]


def names(selection):
    return [item["name"] for item in selection["images"]]


def test_parse_modified_and_added():
    raw = b"M\0services/api/main.py\0A\0services/web/new.js\0"
    entries = parse_name_status_z(raw)
    assert entries[0]["status"] == "M"
    assert entries[0]["counted_paths"] == ["services/api/main.py"]
    assert entries[1]["old_path"] is None
    assert entries[1]["counted_paths"] == ["services/web/new.js"]


def test_parse_rename_counts_both_sides():
    raw = b"R100\0services/api/legacy.py\0services/web/legacy.py\0"
    entries = parse_name_status_z(raw)
    assert entries[0]["status"] == "R100"
    assert entries[0]["counted_paths"] == [
        "services/api/legacy.py",
        "services/web/legacy.py",
    ]


def test_parse_copy_counts_only_destination():
    raw = b"C087\0services/api/legacy.py\0services/web/copy.py\0"
    entries = parse_name_status_z(raw)
    assert entries[0]["counted_paths"] == ["services/web/copy.py"]


def test_parse_deleted_counts_source():
    raw = b"D\0services/web/gone.js\0"
    entries = parse_name_status_z(raw)
    assert entries[0]["status"] == "D"
    assert entries[0]["counted_paths"] == ["services/web/gone.js"]


def test_parse_paths_with_spaces_and_unicode():
    raw = "M\0services/web/页面 一.js\0".encode()
    entries = parse_name_status_z(raw)
    assert entries[0]["counted_paths"] == ["services/web/页面 一.js"]


def test_parse_truncated_rename_raises():
    try:
        parse_name_status_z(b"R100\0only-one-path\0")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")


def test_select_single_image():
    changes = parse_name_status_z(b"M\0services/api/main.py\0")
    selection = select_builds(changes, IMAGES, COMMON)
    assert selection["mode"] == "filtered"
    assert names(selection) == ["api"]


def test_rename_across_directories_selects_both():
    changes = parse_name_status_z(
        b"M\0services/web/app.js\0R100\0services/api/legacy.py\0services/web/legacy.py\0"
    )
    selection = select_builds(changes, IMAGES, COMMON)
    assert names(selection) == ["api", "web"]
    api = next(i for i in selection["images"] if i["name"] == "api")
    web = next(i for i in selection["images"] if i["name"] == "web")
    assert "services/api/legacy.py" in api["matched_paths"]
    assert "services/web/legacy.py" in web["matched_paths"]


def test_common_change_selects_all():
    changes = parse_name_status_z(b"M\0shared/config.yaml\0")
    selection = select_builds(changes, IMAGES, COMMON)
    assert selection["mode"] == "common"
    assert names(selection) == ["api", "web"]


def test_common_nested_change_selects_all():
    changes = parse_name_status_z(b"M\0deploy/charts/api/values.yaml\0")
    selection = select_builds(changes, IMAGES, COMMON)
    assert selection["mode"] == "common"


def test_similar_prefix_is_not_common():
    changes = parse_name_status_z(b"M\0deployment/docs.md\0")
    selection = select_builds(changes, IMAGES, COMMON)
    # Not under deploy/, so unmapped.
    assert selection["mode"] == "none"
    assert selection["unmapped_paths"] == ["deployment/docs.md"]


def test_no_changes_selects_nothing():
    selection = select_builds([], IMAGES, COMMON)
    assert selection["mode"] == "none"
    assert selection["images"] == []


def test_unmapped_change_does_not_select():
    changes = parse_name_status_z(b"M\0README.md\0")
    selection = select_builds(changes, IMAGES, COMMON)
    assert selection["mode"] == "none"
    assert selection["unmapped_paths"] == ["README.md"]


def test_deleted_common_file_selects_all():
    changes = parse_name_status_z(b"D\0deploy/k8s.yaml\0")
    selection = select_builds(changes, IMAGES, COMMON)
    assert selection["mode"] == "common"
