"""Shared pytest fixtures: a fresh seeded sample repository and Flask app."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.config import load_settings  # noqa: E402


def run(repo: Path, *args: str, input_text: str | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        input=input_text.encode() if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "PATH": "/usr/local/bin:/usr/bin:/bin",
        },
    )
    if proc.returncode != 0:
        raise AssertionError(
            "git %s failed: %s" % (" ".join(args), proc.stderr.decode())
        )
    return proc.stdout.decode().strip()


@pytest.fixture()
def env(tmp_path: Path):
    settings = load_settings(
        {
            "DATA_DIR": str(tmp_path / "data"),
            "SAMPLE_REPO_PATH": str(tmp_path / "sample.git"),
            "FETCH_STEP": "2",
            "DEFAULT_MAX_DEPTH": "10",
            "FLASK_SECRET_KEY": "test",
            "SEED_SAMPLE_REPO": "1",
        }
    )
    app = create_app(settings)
    app.config["TESTING"] = True
    return {"app": app, "settings": settings, "client": app.test_client()}


@pytest.fixture()
def empty_history(tmp_path: Path):
    """A bare repo whose branches are crafted per test."""
    work = tmp_path / "craft"
    work.mkdir()
    run(work, "init", "-q", "-b", "main")
    run(work, "config", "user.name", "T")
    run(work, "config", "user.email", "t@example.invalid")
    return work


def commit_files(work: Path, files: dict[str, str | None], message: str) -> str:
    for rel, content in files.items():
        target = work / rel
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
    run(work, "add", "-A")
    run(work, "commit", "-q", "-m", message)
    return run(work, "rev-parse", "HEAD")


def publish_bare(work: Path, bare: Path) -> None:
    if bare.exists():
        shutil.rmtree(bare)
    run(work.parent, "clone", "-q", "--bare", str(work), str(bare))
    run(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
    run(bare, "config", "uploadpack.allowReachableSHA1InWant", "true")
