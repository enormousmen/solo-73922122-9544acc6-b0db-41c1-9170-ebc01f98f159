"""Seed and maintain the local sample git repository used by the demo."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

ENV = {
    "GIT_AUTHOR_NAME": "Sample Bot",
    "GIT_AUTHOR_EMAIL": "sample@example.invalid",
    "GIT_COMMITTER_NAME": "Sample Bot",
    "GIT_COMMITTER_EMAIL": "sample@example.invalid",
}


def _git(repo: Path, *args: str, input_text: str | None = None) -> str:
    import os

    env = os.environ.copy()
    env.update(ENV)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "LC_ALL": "C",
        }
    )
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        input=input_text.encode() if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "git %s failed in %s: %s"
            % (" ".join(args), repo, proc.stderr.decode("utf-8", "replace"))
        )
    return proc.stdout.decode("utf-8", "replace").strip()


def _commit(repo: Path, files: dict[str, str | None], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _branches(repo: Path) -> dict[str, str]:
    out = _git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    result = {}
    for line in out.splitlines():
        name, _, sha = line.partition(" ")
        result[name] = sha
    return result


def build_demo_history(work: Path) -> dict[str, str]:
    """Create a small repository exercising every selection outcome."""
    _git(work, "init", "-q", "--initial-branch=main")
    _git(work, "config", "user.name", "Sample Bot")
    _git(work, "config", "user.email", "sample@example.invalid")

    c0 = _commit(
        work,
        {
            "services/api/main.py": "def handler():\n    return {'ok': True}\n",
            "services/api/legacy.py": "OLD_MODULE = True\n",
            "services/web/app.js": "console.log('hello');\n",
            "shared/config.yaml": "env: dev\n",
            "deploy/k8s.yaml": "replicas: 1\n",
            "README.md": "# Sample monorepo\n",
        },
        "c0: initial layout",
    )
    c1 = _commit(
        work,
        {"services/api/main.py": "def handler():\n    return {'ok': True, 'v': 2}\n"},
        "c1: api v2",
    )
    c2 = _commit(
        work,
        {"services/web/app.js": "console.log('hello v2');\n"},
        "c2: web v2",
    )
    _commit(
        work,
        {"shared/config.yaml": "env: staging\n"},
        "c3: shared config",
    )
    _commit(
        work,
        {"deploy/k8s.yaml": "replicas: 2\n"},
        "c4: deploy replicas",
    )

    # Candidate touching only services/api (base = c2).
    _git(work, "checkout", "-q", "-b", "feature/api-tweak", c2)
    _commit(
        work,
        {"services/api/main.py": "def handler():\n    return {'ok': True, 'v': 3}\n"},
        "api: tighten handler",
    )
    _git(work, "checkout", "-q", "main")

    # Candidate moving a file from services/api to services/web (base = c2).
    _git(work, "checkout", "-q", "-b", "feature/web-move", c2)
    _commit(
        work,
        {
            "services/web/app.js": "console.log('hello v2, moved module');\n",
            "services/api/legacy.py": None,
            "services/web/legacy.py": "OLD_MODULE = True\n",
        },
        "web: move legacy module from api to web",
    )
    _git(work, "checkout", "-q", "main")

    # Candidate touching a common directory (base = c1).
    _git(work, "checkout", "-q", "-b", "feature/deploy", c1)
    _commit(
        work,
        {"deploy/k8s.yaml": "replicas: 3\n"},
        "deploy: bump replicas",
    )
    _git(work, "checkout", "-q", "main")

    # Unrelated root => no merge base.
    _git(work, "checkout", "-q", "--orphan", "feature/orphan")
    _git(work, "rm", "-r", "-q", "--cached", ".")
    for child in work.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    _commit(
        work,
        {"services/web/app.js": "console.log('orphan line');\n"},
        "orphan: unrelated history",
    )
    _git(work, "checkout", "-q", "main")

    # Deep history forked at c0: 30 commits, merge base only visible beyond
    # the default depth limit.
    _git(work, "checkout", "-q", "-b", "feature/deep", c0)
    for i in range(1, 31):
        _commit(
            work,
            {"services/web/deep.txt": "".join("line %d\n" % n for n in range(i))},
            "deep: web commit %d" % i,
        )
    _git(work, "checkout", "-q", "main")

    # Criss-cross pair => two merge bases (A and B).
    _git(work, "branch", "criss-a", c1)
    _git(work, "branch", "criss-b", c1)
    _git(work, "checkout", "-q", "criss-a")
    a_sha = _commit(work, {"services/api/criss_a.txt": "a\n"}, "criss: side a")
    _git(work, "checkout", "-q", "criss-b")
    _commit(work, {"services/web/criss_b.txt": "b\n"}, "criss: side b")
    _git(work, "checkout", "-q", "criss-a")
    _git(work, "merge", "-q", "--no-ff", "-m", "criss: merge b into a", "criss-b")
    _git(work, "checkout", "-q", "criss-b")
    # Merge side A by its recorded SHA (not by the already-merged branch tip).
    _git(work, "merge", "-q", "--no-ff", "-m", "criss: merge a into b", a_sha)
    _git(work, "checkout", "-q", "main")

    return _branches(work)


def ensure_sample_repo(target: Path) -> bool:
    """Create the sample repo at ``target`` if missing.  Returns True if created."""
    target = Path(target)
    if (target / "HEAD").exists():
        return False

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="buildfilter-seed-") as tmp:
        work = Path(tmp) / "work"
        work.mkdir()
        build_demo_history(work)
        _git(
            Path(tmp),
            "clone",
            "-q",
            "--bare",
            str(work),
            str(target),
        )
    for key, value in (
        ("uploadpack.allowAnySHA1InWant", "true"),
        ("uploadpack.allowReachableSHA1InWant", "true"),
        ("gc.auto", "0"),
    ):
        _git(target, "config", key, value)
    return True
