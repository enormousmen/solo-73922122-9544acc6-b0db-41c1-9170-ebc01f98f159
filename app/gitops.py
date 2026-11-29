"""Small, explicit wrapper around the git CLI.

Every invocation receives an argument vector (never a shell string).  The
service only talks to the configured sample repository and to per-session
bare cache repositories.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence


class GitError(RuntimeError):
    def __init__(self, args: Sequence[str], returncode: int, stderr: str):
        self.args_list = [str(a) for a in args]
        self.returncode = returncode
        self.stderr = stderr.strip()
        super().__init__(
            "git %s failed (exit %s): %s"
            % (" ".join(self.args_list), returncode, self.stderr[:1200])
        )


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
            "LANG": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
    )
    if extra:
        env.update(extra)
    return env


def run_git(
    args: Sequence[str],
    *,
    cwd: Path | str | None = None,
    input_bytes: bytes | None = None,
    env_extra: dict[str, str] | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess:
    """Run git, returning the completed process with bytes stdout/stderr."""
    cmd = ["git", *[str(a) for a in args]]
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_env(env_extra),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(cmd, 124, "timed out after %ss" % timeout) from exc


def git_text(
    args: Sequence[str],
    *,
    cwd: Path | str | None = None,
    input_bytes: bytes | None = None,
    env_extra: dict[str, str] | None = None,
    timeout: int = 180,
) -> str:
    proc = run_git(
        args, cwd=cwd, input_bytes=input_bytes, env_extra=env_extra, timeout=timeout
    )
    if proc.returncode != 0:
        raise GitError(args, proc.returncode, proc.stderr.decode("utf-8", "replace"))
    return proc.stdout.decode("utf-8", "replace")


def git_text_allow_fail(
    args: Sequence[str],
    *,
    cwd: Path | str | None = None,
    allowed: Iterable[int] = (0,),
    timeout: int = 180,
) -> tuple[int, str, str]:
    proc = run_git(args, cwd=cwd, timeout=timeout)
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    if proc.returncode not in set(allowed):
        raise GitError(args, proc.returncode, err)
    return proc.returncode, out, err


# ---------------------------------------------------------------------------
# sample repository operations


@dataclass(frozen=True)
class RemoteBranch:
    name: str
    sha: str


def list_remote_branches(repo_url: str, timeout: int = 30) -> list[RemoteBranch]:
    """List heads of the sample repository without fetching any history."""
    out = git_text(
        ["ls-remote", "--heads", "--", repo_url],
        timeout=timeout,
    )
    branches: list[RemoteBranch] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        sha, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/"):
            branches.append(RemoteBranch(ref[len("refs/heads/") :], sha.strip()))
    branches.sort(key=lambda b: b.name)
    return branches


def resolve_branch(repo_url: str, branch: str, timeout: int = 30) -> str:
    # Branch names come from list_remote_branches in the routes, and are
    # compared exactly.  check-ref-format is a second line of defence.
    git_text(["check-ref-format", "--branch", branch], timeout=timeout)
    branches = {b.name: b.sha for b in list_remote_branches(repo_url, timeout=timeout)}
    if branch not in branches:
        raise ValueError("branch %r not found in sample repository" % branch)
    return branches[branch]


def init_cache_repo(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if (path / "HEAD").exists():
        return
    git_text(["init", "--bare", "--quiet", str(path)])
    git_text(["config", "gc.auto", "0"], cwd=path)
    git_text(["config", "maintenance.auto", "false"], cwd=path)


def fetch_commit(
    cache_repo: Path,
    repo_url: str,
    sha: str,
    depth: int,
    timeout: int = 180,
) -> None:
    """Fetch exactly one commit SHA with a shallow depth limit."""
    git_text(
        [
            "fetch",
            "--quiet",
            "--no-tags",
            "--depth=%d" % depth,
            "--",
            repo_url,
            sha,
        ],
        cwd=cache_repo,
        timeout=timeout,
    )
    # Prove the object really arrived (and is a commit).
    git_text(["cat-file", "-e", sha + "^{commit}"], cwd=cache_repo, timeout=30)


def shallow_boundaries(cache_repo: Path) -> set[str]:
    git_path = git_text(["rev-parse", "--git-path", "shallow"], cwd=cache_repo).strip()
    candidate = Path(git_path)
    if not candidate.is_absolute():
        candidate = cache_repo / candidate
    if not candidate.exists():
        return set()
    return {line.strip() for line in candidate.read_text().splitlines() if line.strip()}


def is_shallow(cache_repo: Path) -> bool:
    return bool(shallow_boundaries(cache_repo))


def merge_bases(cache_repo: Path, release_sha: str, candidate_sha: str) -> list[str]:
    code, out, err = git_text_allow_fail(
        ["merge-base", "--all", release_sha, candidate_sha],
        cwd=cache_repo,
        allowed=(0, 1),
    )
    if code == 1 and not out.strip():
        if err.strip() and "fatal" in err.lower():
            # A missing object or other hard failure, not "no common ancestor".
            raise GitError(["merge-base", "--all", release_sha, candidate_sha], code, err)
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# tree snapshots (used by the pre-release manifest carry-over rule)
#
# The rule says: a missing image digest may be reused from the active
# pre-release version only when, for that image, every source directory and
# every common directory is identical between the active version's commit and
# the new candidate commit.  Identity is decided from git tree objects: an
# added or removed file, a changed blob hash, or a changed mode all count as a
# change.  ``git ls-tree -r -z`` reports exactly those four fields.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str  # blob / tree / commit
    oid: str
    path: str


def ls_tree_entries(repo: Path, commit: str) -> list[TreeEntry]:
    """List every recursive tree entry reachable from ``commit``.

    Missing commits or an empty tree both surface naturally: the caller gets a
    GitError for an unknown commit and an empty list for an empty tree.
    """
    proc = run_git(
        ["ls-tree", "-r", "-z", commit],
        cwd=repo,
        timeout=60,
    )
    if proc.returncode != 0:
        raise GitError(
            ["ls-tree", "-r", "-z", commit],
            proc.returncode,
            proc.stderr.decode("utf-8", "replace"),
        )
    tokens = proc.stdout.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    entries: list[TreeEntry] = []
    for token in tokens:
        if not token:
            continue
        meta, _, path_b = token.partition(b"\t")
        mode_b, kind_b, oid_b = meta.split(b" ", 2)
        entries.append(
            TreeEntry(
                mode=mode_b.decode("ascii"),
                kind=kind_b.decode("ascii"),
                oid=oid_b.decode("ascii"),
                path=path_b.decode("utf-8", "surrogateescape"),
            )
        )
    return entries


def directory_snapshot(entries: Sequence[TreeEntry], directory: str) -> dict[str, tuple[str, str]]:
    """Map ``path -> (mode, oid)`` for every blob under ``directory``.

    Only blobs participate in the identity rule: blob hashes capture content and
    the mode field captures file mode, so any addition, deletion, content or
    mode change changes the mapping.  Submodule (gitlink) entries are ignored,
    matching the sample repository which contains none.
    """
    directory = directory.rstrip("/")
    snapshot: dict[str, tuple[str, str]] = {}
    for entry in entries:
        if entry.kind != "blob":
            continue
        if entry.path == directory or entry.path.startswith(directory + "/"):
            snapshot[entry.path] = (entry.mode, entry.oid)
    return snapshot


def directories_identical(
    entries_a: Sequence[TreeEntry],
    entries_b: Sequence[TreeEntry],
    directories: Sequence[str],
) -> bool:
    """True when every named directory is blob-for-blob identical in both trees."""
    for directory in directories:
        if directory_snapshot(entries_a, directory) != directory_snapshot(
            entries_b, directory
        ):
            return False
    return True


# ---------------------------------------------------------------------------
# diff parsing


def _under(path: str, directory: str) -> bool:
    directory = directory.rstrip("/")
    return path == directory or path.startswith(directory + "/")


def parse_name_status_z(raw: bytes) -> list[dict]:
    """Parse ``git diff --name-status -z -M`` output.

    Returns entries shaped like::

        {"status": "M", "old_path": None, "new_path": "a/b"}
        {"status": "R100", "old_path": "a/b", "new_path": "c/d"}

    ``counted_paths`` contains every path that should trigger a build.  For a
    rename both sides count, so moving a file between two image directories
    selects both images.  For a copy only the new path counts.
    """
    tokens = raw.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    entries: list[dict] = []
    i = 0

    def dec(value: bytes) -> str:
        return value.decode("utf-8", "surrogateescape")

    while i < len(tokens):
        status = dec(tokens[i])
        i += 1
        if not status:
            continue
        letter = status[0]
        if letter in ("R", "C"):
            if i + 1 >= len(tokens):
                raise ValueError("truncated rename/copy record in git diff output")
            old_path = dec(tokens[i])
            new_path = dec(tokens[i + 1])
            i += 2
            entry = {
                "status": status,
                "old_path": old_path,
                "new_path": new_path,
                "counted_paths": [old_path, new_path]
                if letter == "R"
                else [new_path],
            }
        else:
            if i >= len(tokens):
                raise ValueError("truncated record in git diff output")
            path = dec(tokens[i])
            i += 1
            entry = {
                "status": status,
                "old_path": None,
                "new_path": path,
                "counted_paths": [path],
            }
        entries.append(entry)
    return entries


def diff_commit_changes(cache_repo: Path, base: str, candidate: str) -> list[dict]:
    proc = run_git(
        [
            "diff",
            "--name-status",
            "-z",
            "--find-renames",
            "--no-ext-diff",
            "--no-color",
            base,
            candidate,
        ],
        cwd=cache_repo,
    )
    if proc.returncode != 0:
        raise GitError(
            ["diff", base, candidate],
            proc.returncode,
            proc.stderr.decode("utf-8", "replace"),
        )
    return parse_name_status_z(proc.stdout)


# ---------------------------------------------------------------------------
# build selection


def select_builds(
    changes: list[dict],
    images: Sequence[dict],
    common_paths: Sequence[str],
) -> dict:
    """Map a base->candidate diff onto the image build list.

    ``images`` is a sequence of ``{"name", "dirs", "description"}``.
    A change touching any common path selects every image.  Otherwise every
    image with at least one changed path in its directories is selected.
    Paths outside all configured directories are reported but build nothing.
    """
    all_names = [img["name"] for img in images]
    common_hits: list[str] = []
    unmapped: set[str] = set()
    matched_by_image: dict[str, set[str]] = {name: set() for name in all_names}

    for entry in changes:
        for path in entry.get("counted_paths", []):
            if any(_under(path, common) for common in common_paths):
                common_hits.append(path)
                continue
            hit = False
            for img in images:
                if any(_under(path, d) for d in img["dirs"]):
                    matched_by_image[img["name"]].add(path)
                    hit = True
            if not hit:
                unmapped.add(path)

    common_hits = sorted(set(common_hits))
    changed_paths = [
        {
            "status": entry["status"],
            "old_path": entry.get("old_path"),
            "new_path": entry.get("new_path"),
            "counted_paths": entry.get("counted_paths", []),
        }
        for entry in changes
    ]

    if common_hits:
        selected = [
            {
                "name": img["name"],
                "dirs": list(img["dirs"]),
                "reason": "common paths changed: " + ", ".join(common_hits),
                "matched_paths": common_hits,
            }
            for img in images
        ]
        mode = "common"
        summary = "公共目录有改动，全部镜像重建：%s" % ", ".join(common_hits)
    else:
        selected = [
            {
                "name": img["name"],
                "dirs": list(img["dirs"]),
                "reason": "source changed: " + ", ".join(sorted(matched_by_image[img["name"]])),
                "matched_paths": sorted(matched_by_image[img["name"]]),
            }
            for img in images
            if matched_by_image[img["name"]]
        ]
        if selected:
            mode = "filtered"
            summary = "按目录变化选择 %d 个镜像：%s" % (
                len(selected),
                ", ".join(item["name"] for item in selected),
            )
        else:
            mode = "none"
            summary = "已确认基准，但没有镜像目录发生变化；无需构建。"

    return {
        "mode": mode,
        "summary": summary,
        "images": selected,
        "changed_paths": changed_paths,
        "common_paths": list(common_paths),
        "unmapped_paths": sorted(unmapped),
    }


def full_build_selection(
    images: Sequence[dict],
    common_paths: Sequence[str],
    reason: str,
    changes: list[dict] | None = None,
) -> dict:
    selected = [
        {
            "name": img["name"],
            "dirs": list(img["dirs"]),
            "reason": reason,
            "matched_paths": [],
        }
        for img in images
    ]
    return {
        "mode": "full",
        "summary": "建议全量构建：%s" % reason,
        "images": selected,
        "changed_paths": changes or [],
        "common_paths": list(common_paths),
        "unmapped_paths": [],
    }


# ---------------------------------------------------------------------------
# advancing a branch in the sample repository (used by the demo page)


def _check_advance_path(path: str) -> None:
    if not path or "\0" in path or "\n" in path or "\r" in path:
        raise ValueError("invalid file path")
    if path.startswith("/") or path.startswith("\\"):
        raise ValueError("file path must be relative")
    parts = path.replace("\\", "/").split("/")
    if any(part in ("", ".", "..", ".git") for part in parts):
        raise ValueError("file path must not contain empty, '.', '..' or '.git' segments")
    if path.endswith("/"):
        raise ValueError("file path must name a file")


def advance_branch(
    repo_path: Path,
    branch: str,
    file_path: str,
    content: str,
    message: str,
    *,
    timeout: int = 60,
) -> dict:
    """Create a new commit on ``branch`` in the local sample repository.

    Uses plumbing commands so no worktree checkout is required.  The branch
    ref is updated with a compare-and-swap; a concurrent movement fails rather
    than overwriting.
    """
    git_text(["check-ref-format", "--branch", branch], timeout=timeout)
    _check_advance_path(file_path)
    if len(content.encode("utf-8")) > 64 * 1024:
        raise ValueError("content too large (limit 64 KiB)")
    message = (message or "advance sample branch").strip()
    if len(message) > 500:
        raise ValueError("commit message too long")

    repo_path = Path(repo_path)
    ref = "refs/heads/" + branch
    old_sha = git_text(["rev-parse", "--verify", ref], cwd=repo_path).strip()

    blob_sha = git_text(
        ["hash-object", "-w", "--stdin"],
        cwd=repo_path,
        input_bytes=content.encode("utf-8"),
    ).strip()

    import tempfile

    fd, index_name = tempfile.mkstemp(prefix="buildfilter-index-")
    os.close(fd)
    index_path = Path(index_name)
    try:
        index_path.unlink(missing_ok=True)
        env = {"GIT_INDEX_FILE": str(index_path)}
        git_text(["read-tree", old_sha], cwd=repo_path, env_extra=env)
        git_text(
            [
                "update-index",
                "--add",
                "--cacheinfo",
                "100644,%s,%s" % (blob_sha, file_path),
            ],
            cwd=repo_path,
            env_extra=env,
        )
        tree_sha = git_text(["write-tree"], cwd=repo_path, env_extra=env).strip()
    finally:
        index_path.unlink(missing_ok=True)

    ident_env = {
        "GIT_AUTHOR_NAME": "Build Filter Demo",
        "GIT_AUTHOR_EMAIL": "build-filter@example.invalid",
        "GIT_COMMITTER_NAME": "Build Filter Demo",
        "GIT_COMMITTER_EMAIL": "build-filter@example.invalid",
    }
    new_sha = git_text(
        ["commit-tree", tree_sha, "-p", old_sha, "-m", message],
        cwd=repo_path,
        env_extra=ident_env,
    ).strip()

    proc = run_git(
        ["update-ref", ref, new_sha, old_sha],
        cwd=repo_path,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "branch moved concurrently; update-ref failed: "
            + proc.stderr.decode("utf-8", "replace").strip()
        )

    return {"branch": branch, "old_sha": old_sha, "new_sha": new_sha, "path": file_path}
