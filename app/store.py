"""Session persistence and the fetch / merge-base state machine.

Each review session is one JSON document plus one bare cache repository.  The
two endpoint SHAs are pinned when the session is created, and every later
fetch uses those exact SHAs.  Advancing a branch in the sample repository
while a fetch is paused therefore cannot change what is being reviewed.

Trust rule for a merge base under shallow history
-------------------------------------------------
A shallow boundary commit is a commit whose parents were deliberately not
fetched, so its hidden ancestry is unknown.  A merge base ``B`` computed in
such a graph is trustworthy exactly when every shallow boundary is an ancestor
of ``B`` (reachable from ``B`` inside the truncated graph).

Why this is enough: every hidden commit descends from some boundary, and every
boundary is an ancestor of ``B``, so all hidden commits are ancestors of ``B``.
They therefore cannot be maximal common ancestors alongside ``B``, and cannot
be incomparable to ``B``.  ``B`` is consequently the unique merge base of the
real, untruncated history as well.

If any boundary lies outside ``B``'s ancestry, the cut-off history may hide a
second, incomparable merge base.  In that case we keep deepening while depth
remains, and otherwise recommend a full build.  The same applies when no base
is found at all while the repository is shallow.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import gitops
from . import releases
from .config import Settings

PHASE_NEW = "new"
PHASE_PARTIAL = "partial"
PHASE_READY = "ready"
PHASE_FULL = "full"

# Receipt states surfaced on the session page (mirrors app/releases.py).
RECEIPT_STATE_LABELS = {
    "complete": "齐全待发布",
    "comparing": "目录比对中",
    "published": "已发布",
    "blocked": "需补建",
    "rejected": "已拒绝",
}

PHASE_LABELS = {
    PHASE_NEW: "已记录两端提交，尚未拉取",
    PHASE_PARTIAL: "拉取中，合并基准尚未确认",
    PHASE_READY: "已确认唯一合并基准",
    PHASE_FULL: "建议全量构建",
}


class SessionNotFound(KeyError):
    pass


class SessionError(RuntimeError):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_session_id(value: str) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(c in "0123456789abcdef" for c in value)
    )


class Store:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.settings.session_dir.mkdir(parents=True, exist_ok=True)
        self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
        self._locks_guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}
        # The active manifest is a single global document with its own lock,
        # independent of per-session locks.
        self._manifest_lock = threading.RLock()

    # -- locking / files ---------------------------------------------------

    def lock_for(self, session_id: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self._locks[session_id] = lock
            return lock

    def _path(self, session_id: str) -> Path:
        if not _valid_session_id(session_id):
            raise SessionNotFound(session_id)
        return self.settings.session_dir / (session_id + ".json")

    def cache_repo(self, session_id: str) -> Path:
        return self.settings.cache_dir / (session_id + ".git")

    @property
    def manifest_path(self) -> Path:
        return self.settings.data_dir / "active-manifest.json"

    def list(self) -> list[dict]:
        sessions = []
        for path in self.settings.session_dir.glob("*.json"):
            try:
                sessions.append(json.loads(path.read_text()))
            except (OSError, json.JSONDecodeError):
                continue
        sessions.sort(key=lambda s: s.get("created_at", ""), reverse=True)
        return sessions

    def get(self, session_id: str) -> dict:
        try:
            return json.loads(self._path(session_id).read_text())
        except FileNotFoundError as exc:
            raise SessionNotFound(session_id) from exc

    def save(self, session: dict) -> None:
        session["updated_at"] = utcnow()
        path = self._path(session["id"])
        tmp = path.with_name(path.name + ".tmp-%d" % os.getpid())
        tmp.write_text(json.dumps(session, ensure_ascii=False, indent=2))
        os.replace(tmp, path)

    def delete(self, session_id: str) -> None:
        with self.lock_for(session_id):
            self._path(session_id).unlink(missing_ok=True)
            shutil.rmtree(self.cache_repo(session_id), ignore_errors=True)

    # -- active pre-release manifest ---------------------------------------

    def load_active_manifest(self) -> dict | None:
        """Read the currently effective manifest, or None before first publish."""
        with self._manifest_lock:
            try:
                return json.loads(self.manifest_path.read_text())
            except FileNotFoundError:
                return None
            except (OSError, json.JSONDecodeError):
                return None

    def _write_active_manifest(self, manifest: dict) -> None:
        path = self.manifest_path
        tmp = path.with_name(path.name + ".tmp-%d" % os.getpid())
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        os.replace(tmp, path)

    def manifest_view(self) -> dict:
        """JSON-API payload describing the active manifest and receipt counts."""
        with self._manifest_lock:
            active = self.load_active_manifest()
            pending = 0
            for session in self.list():
                for receipt in session.get("receipts", []):
                    if receipt["state"] == "comparing":
                        pending += 1
            return {
                "active": active,
                "pending_receipts": pending,
                "images": self.settings.image_names(),
                "common_paths": list(self.settings.common_paths),
                "updated_at": utcnow(),
            }

    # -- receipt workflow ---------------------------------------------------

    def submit_receipt(self, session_id: str, form: dict[str, str]) -> dict:
        """Accept a build receipt for the session's pinned candidate commit.

        Complete receipts publish atomically.  Partial receipts are parked in
        the ``comparing`` state without touching the active manifest.
        """
        with self.lock_for(session_id):
            session = self.get(session_id)
            settings = self.settings
            try:
                commit, digests = releases.parse_receipt_form(
                    form, settings.image_names()
                )
                with self._manifest_lock:
                    active = self.load_active_manifest()
                    record = releases.build_receipt(
                        session_id=session_id,
                        pinned_candidate=session["pinned"]["candidate"],
                        submitted_commit=commit,
                        submitted_digests=digests,
                        images=settings.images,
                        common_paths=settings.common_paths,
                        active=active,
                        repo_path=settings.sample_repo,
                    )

                    published_manifest = None
                    if record["state"] == "complete":
                        published_manifest = releases.manifest_from_receipt(
                            record,
                            images=settings.images,
                            source_session_id=session_id,
                            now=utcnow(),
                            previous=active,
                        )
                        record["state"] = "published"
                        record["detail"] = (
                            "全套摘要齐全，候选提交 %s 与全套摘要已一起生效"
                            % commit[:10]
                        )
                        self._write_active_manifest(published_manifest)

                    self._append_receipt(session, record)
                    self.save(session)
            except releases.ReceiptError as exc:
                raise SessionError(str(exc)) from exc
            return {"session": session, "receipt": record, "manifest": published_manifest}

    def recheck_pending_receipt(self, session_id: str, receipt_index: int) -> dict:
        """Re-judge a parked receipt against the manifest effective *now*.

        On success the carried-over manifest is swapped in atomically; on
        failure the receipt becomes ``blocked`` with the images that need
        rebuilding, while the active manifest stays in effect.
        """
        with self.lock_for(session_id):
            session = self.get(session_id)
            receipts = session.setdefault("receipts", [])
            if not (0 <= receipt_index < len(receipts)):
                raise SessionError("找不到这笔待比对回执")
            record = receipts[receipt_index]
            if record["state"] != "comparing":
                raise SessionError("只有“目录比对中”的回执才能重判")

            settings = self.settings
            try:
                with self._manifest_lock:
                    active = self.load_active_manifest()
                    updated = releases.recheck_receipt(
                        record,
                        active=active,
                        images=settings.images,
                        common_paths=settings.common_paths,
                        repo_path=settings.sample_repo,
                    )

                    published_manifest = None
                    if updated["state"] == "published":
                        published_manifest = releases.manifest_from_receipt(
                            updated,
                            images=settings.images,
                            source_session_id=session_id,
                            now=utcnow(),
                            previous=active,
                        )
                        self._write_active_manifest(published_manifest)

                    receipts[receipt_index] = updated
                    self._event(
                        session,
                        "receipt",
                        "回执重判：%s" % updated["detail"],
                        state=updated["state"],
                        rebuild=[item["name"] for item in updated["rebuild"]],
                    )
                    self.save(session)
            except (releases.ReceiptError, gitops.GitError) as exc:
                raise SessionError("目录树比对失败：%s" % exc) from exc
            return {"session": session, "receipt": updated, "manifest": published_manifest}

    def _append_receipt(self, session: dict, record: dict) -> None:
        record = dict(record)
        record["at"] = utcnow()
        session.setdefault("receipts", []).append(record)
        session["receipts"] = session["receipts"][-50:]
        self._event(
            session,
            "receipt",
            "收到回执：%s" % record["detail"],
            state=record["state"],
            commit=record["commit"],
        )

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _event(session: dict, kind: str, message: str, **data) -> None:
        session["events"].append(
            {"at": utcnow(), "kind": kind, "message": message, "data": data}
        )
        session["events"] = session["events"][-120:]

    def _commit_info(self, cache: Path, sha: str) -> dict:
        out = gitops.git_text(
            ["show", "-s", "--format=%H%x00%h%x00%s%x00%an%x00%aI", sha],
            cwd=cache,
            timeout=30,
        )
        parts = out.strip("\n").split("\0")
        if len(parts) != 5:
            return {"sha": sha, "short": sha[:8], "subject": "", "author": "", "date": ""}
        return {
            "sha": parts[0],
            "short": parts[1],
            "subject": parts[2],
            "author": parts[3],
            "date": parts[4],
        }

    def refresh_live_tips(self, session: dict) -> None:
        try:
            branches = {
                b.name: b.sha
                for b in gitops.list_remote_branches(session["repo_url"])
            }
        except gitops.GitError:
            return
        session["live_tips"] = {
            session["release_branch"]: branches.get(session["release_branch"], ""),
            session["candidate_branch"]: branches.get(session["candidate_branch"], ""),
        }

    # -- creation ----------------------------------------------------------

    def create_session(
        self, release_branch: str, candidate_branch: str, max_depth: int
    ) -> dict:
        if not isinstance(max_depth, int) or max_depth < 1:
            raise SessionError("拉取深度上限必须是正整数")
        if max_depth > 100:
            raise SessionError("拉取深度上限不能超过 100")
        if not release_branch or not candidate_branch:
            raise SessionError("请选择发布分支和候选分支")
        if release_branch == candidate_branch:
            raise SessionError("发布分支与候选分支不能相同")

        repo_url = self.settings.repo_url
        try:
            release_sha = gitops.resolve_branch(repo_url, release_branch)
            candidate_sha = gitops.resolve_branch(repo_url, candidate_branch)
        except (gitops.GitError, ValueError) as exc:
            raise SessionError("无法解析分支：%s" % exc) from exc

        session_id = uuid.uuid4().hex
        now = utcnow()
        session = {
            "id": session_id,
            "created_at": now,
            "updated_at": now,
            "repo_url": repo_url,
            "release_branch": release_branch,
            "candidate_branch": candidate_branch,
            "pinned": {"release": release_sha, "candidate": candidate_sha},
            "max_depth": max_depth,
            "step": self.settings.fetch_step,
            "depth": 0,
            "paused": False,
            "phase": PHASE_NEW,
            "fetch": {
                "release": {"ok": None, "depth": 0, "error": None},
                "candidate": {"ok": None, "depth": 0, "error": None},
            },
            "live_tips": {
                release_branch: release_sha,
                candidate_branch: candidate_sha,
            },
            "branch_advances": [],
            "analysis": None,
            "receipts": [],
            "events": [],
        }
        self._event(
            session,
            "created",
            "记录发布提交 %s 与候选提交 %s"
            % (release_sha[:8], candidate_sha[:8]),
            release=release_sha,
            candidate=candidate_sha,
        )
        self.save(session)
        gitops.init_cache_repo(self.cache_repo(session_id))
        return session

    # -- fetch -------------------------------------------------------------

    def fetch_step(self, session_id: str) -> dict:
        with self.lock_for(session_id):
            session = self.get(session_id)
            if session["paused"]:
                raise SessionError("拉取已暂停，请先点“继续拉取”")
            if session["phase"] == PHASE_READY:
                raise SessionError("合并基准已确认，无需继续拉取")
            if session["depth"] >= session["max_depth"]:
                raise SessionError("已达到拉取深度上限；可点“分析当前状态”查看结论")

            self.refresh_live_tips(session)
            new_depth = min(
                session["max_depth"], session["depth"] + session["step"]
            )
            cache = self.cache_repo(session_id)
            gitops.init_cache_repo(cache)

            errors: dict[str, str] = {}
            for side in ("release", "candidate"):
                sha = session["pinned"][side]
                branch = session["%s_branch" % side]
                try:
                    gitops.fetch_commit(
                        cache,
                        session["repo_url"],
                        sha,
                        new_depth,
                        timeout=self.settings.fetch_timeout,
                    )
                except gitops.GitError as exc:
                    errors[side] = "%s(%s): %s" % (branch, sha[:8], exc)
                    session["fetch"][side].update({"ok": False, "error": str(exc)})
                    self._event(
                        session,
                        "fetch-failed",
                        "%s 的记录提交拉取失败" % branch,
                        side=side,
                        sha=sha,
                        error=str(exc),
                    )

            if errors:
                # Session depth stays where it was so the step can be retried;
                # records are only advanced as a whole on success.
                self.save(session)
                raise SessionError(
                    "限深 %d 拉取失败；会话深度未推进，可重试。%s"
                    % (new_depth, "；".join(errors.values()))
                )

            for side in ("release", "candidate"):
                session["fetch"][side].update(
                    {"ok": True, "depth": new_depth, "error": None}
                )
            session["depth"] = new_depth
            self._event(
                session,
                "fetch",
                "按限深 %d 拉取两端记录提交（step=%d）"
                % (new_depth, session["step"]),
                depth=new_depth,
            )
            self._evaluate(session)
            self.save(session)
            return session

    # -- pause / resume ----------------------------------------------------

    def pause(self, session_id: str) -> dict:
        with self.lock_for(session_id):
            session = self.get(session_id)
            if session["phase"] not in (PHASE_NEW, PHASE_PARTIAL):
                raise SessionError("当前阶段无法暂停拉取")
            if session["paused"]:
                raise SessionError("拉取已经处于暂停状态")
            session["paused"] = True
            self._event(
                session, "paused", "暂停拉取；期间推进样仓分支不会影响已记录提交"
            )
            self.save(session)
            return session

    def resume(self, session_id: str) -> dict:
        with self.lock_for(session_id):
            session = self.get(session_id)
            if not session["paused"]:
                raise SessionError("拉取未处于暂停状态")
            session["paused"] = False
            self.refresh_live_tips(session)
            self._event(session, "resumed", "继续拉取，仍按创建时记录的提交计算")
            self.save(session)
            return session

    # -- advance the sample repository -------------------------------------

    def advance_sample_branch(
        self,
        session_id: str,
        branch: str,
        file_path: str,
        content: str,
        message: str,
    ) -> dict:
        with self.lock_for(session_id):
            session = self.get(session_id)
            if not session["paused"]:
                raise SessionError("请先暂停拉取，再推进样仓分支")
            allowed = (session["release_branch"], session["candidate_branch"])
            if branch not in allowed:
                raise SessionError("只能推进本会话的发布或候选分支")
            try:
                result = gitops.advance_branch(
                    self.settings.sample_repo, branch, file_path, content, message
                )
            except (gitops.GitError, ValueError, RuntimeError) as exc:
                raise SessionError("推进分支失败：%s" % exc) from exc

            session["branch_advances"].append(
                {
                    "at": utcnow(),
                    "branch": branch,
                    "old_sha": result["old_sha"],
                    "new_sha": result["new_sha"],
                    "path": result["path"],
                }
            )
            self.refresh_live_tips(session)
            self._event(
                session,
                "advance",
                "样仓分支 %s 推进 %s -> %s（本会话仍按记录提交 %s 计算）"
                % (
                    branch,
                    result["old_sha"][:8],
                    result["new_sha"][:8],
                    session["pinned"][
                        "release" if branch == session["release_branch"] else "candidate"
                    ][:8],
                ),
                branch=branch,
                old_sha=result["old_sha"],
                new_sha=result["new_sha"],
            )
            self.save(session)
            return {"session": session, "advance": result}

    # -- analysis ----------------------------------------------------------

    def analyze(self, session_id: str) -> dict:
        with self.lock_for(session_id):
            session = self.get(session_id)
            self.refresh_live_tips(session)
            self._evaluate(session)
            self.save(session)
            return session

    def view(self, session_id: str) -> dict:
        """Return the stored session with freshly detected branch tips only.

        Unlike :meth:`analyze` this does not re-evaluate the merge base, so a
        page refresh cannot change the phase on its own.
        """
        with self.lock_for(session_id):
            session = self.get(session_id)
            self.refresh_live_tips(session)
            self.save(session)
            return session

    def _is_ancestor(self, cache: Path, ancestor: str, descendant: str) -> bool:
        proc = gitops.run_git(
            ["merge-base", "--is-ancestor", ancestor, descendant],
            cwd=cache,
            timeout=30,
        )
        if proc.returncode == 0:
            return True
        if proc.returncode == 1:
            return False
        raise gitops.GitError(
            ["merge-base", "--is-ancestor", ancestor, descendant],
            proc.returncode,
            proc.stderr.decode("utf-8", "replace"),
        )

    def _base_trusted(self, cache: Path, base: str, boundaries: set[str]) -> bool:
        # All truncated ancestry must lie below the base.  A boundary that is
        # not reachable from the base could hide an incomparable merge base.
        for boundary in boundaries:
            if not self._is_ancestor(cache, boundary, base):
                return False
        return True

    def _evaluate(self, session: dict) -> None:
        """Recompute phase and analysis from the commits in the cache."""
        cache = self.cache_repo(session["id"])
        settings = self.settings
        release_sha = session["pinned"]["release"]
        candidate_sha = session["pinned"]["candidate"]
        images = settings.images
        common = settings.common_paths

        def info(sha: str) -> dict | None:
            try:
                return self._commit_info(cache, sha)
            except gitops.GitError:
                return None

        endpoints = {}
        for side in ("release", "candidate"):
            branch = session["%s_branch" % side]
            endpoints[side] = {
                "side": side,
                "label": "发布" if side == "release" else "候选",
                "branch": branch,
                "pinned_sha": session["pinned"][side],
                "live_sha": session["live_tips"].get(branch, ""),
                "commit": info(session["pinned"][side]),
                "fetch": session["fetch"][side],
            }

        boundaries = gitops.shallow_boundaries(cache)
        depth = session["depth"]
        at_limit = depth >= session["max_depth"]

        def snapshot(status: str, reason_code: str, reason: str, **extra) -> dict:
            data = {
                "status": status,
                "reason_code": reason_code,
                "reason": reason,
                "bases": [],
                "base": None,
                "base_commit": None,
                "boundaries": sorted(boundaries),
                "shallow": bool(boundaries),
                "depth": depth,
                "max_depth": session["max_depth"],
                "endpoints": endpoints,
                "selection": None,
            }
            data.update(extra)
            return data

        missing = [side for side in ("release", "candidate") if endpoints[side]["commit"] is None]
        if missing:
            labels = "、".join(endpoints[s]["label"] for s in missing)
            reason = "记录的%s提交尚未取得（当前限深 %d）" % (labels, depth)
            if at_limit:
                session["phase"] = PHASE_FULL
                session["analysis"] = snapshot(
                    "full",
                    "commit-unavailable",
                    reason + "，已到深度上限",
                    selection=gitops.full_build_selection(
                        images, common, "无法取得记录提交：" + labels
                    ),
                )
                self._event(session, "analysis", session["analysis"]["reason"])
            else:
                session["phase"] = PHASE_PARTIAL
                session["analysis"] = snapshot(
                    "pending", "commit-unavailable", reason + "，可继续拉取"
                )
            return

        try:
            bases = gitops.merge_bases(cache, release_sha, candidate_sha)
        except gitops.GitError as exc:
            session["phase"] = PHASE_FULL
            session["analysis"] = snapshot(
                "full",
                "merge-base-failed",
                "无法计算合并基准：%s" % exc,
                selection=gitops.full_build_selection(
                    images, common, "合并基准计算失败"
                ),
            )
            return

        if len(bases) > 1:
            session["phase"] = PHASE_FULL
            session["analysis"] = snapshot(
                "full",
                "multiple-bases",
                "合并基准不唯一（%d 个：%s），不能确定目录变化的起点"
                % (len(bases), ", ".join(b[:8] for b in bases)),
                bases=bases,
                selection=gitops.full_build_selection(images, common, "合并基准不唯一"),
            )
            self._event(session, "analysis", session["analysis"]["reason"])
            return

        if not bases:
            if boundaries and not at_limit:
                session["phase"] = PHASE_PARTIAL
                session["analysis"] = snapshot(
                    "pending",
                    "shallow-limited",
                    "限深 %d 内尚未找到合并基准；可继续加深拉取" % depth,
                )
            elif boundaries:
                session["phase"] = PHASE_FULL
                session["analysis"] = snapshot(
                    "full",
                    "shallow-limited",
                    "限深 %d 内受浅历史限制，无法确认合并基准（可能存在更深的共同祖先）"
                    % depth,
                    selection=gitops.full_build_selection(
                        images, common, "受浅历史限制，基准无法确认"
                    ),
                )
                self._event(session, "analysis", session["analysis"]["reason"])
            else:
                session["phase"] = PHASE_FULL
                session["analysis"] = snapshot(
                    "full",
                    "no-base",
                    "两端提交没有共同祖先（合并基准缺失）",
                    selection=gitops.full_build_selection(
                        images, common, "合并基准缺失"
                    ),
                )
                self._event(session, "analysis", session["analysis"]["reason"])
            return

        base = bases[0]
        try:
            trusted = self._base_trusted(cache, base, boundaries)
        except gitops.GitError:
            trusted = False

        if not trusted:
            if not at_limit:
                session["phase"] = PHASE_PARTIAL
                session["analysis"] = snapshot(
                    "pending",
                    "shallow-limited",
                    "候选基准 %s 的浅历史截断范围无法在限深 %d 内确认；可继续加深"
                    % (base[:8], depth),
                    bases=bases,
                )
            else:
                session["phase"] = PHASE_FULL
                session["analysis"] = snapshot(
                    "full",
                    "shallow-limited",
                    "受浅历史限制，无法确认基准 %s 是否唯一（已到限深 %d）"
                    % (base[:8], depth),
                    bases=bases,
                    selection=gitops.full_build_selection(
                        images, common, "受浅历史限制，基准无法确认"
                    ),
                )
                self._event(session, "analysis", session["analysis"]["reason"])
            return

        try:
            changes = gitops.diff_commit_changes(cache, base, candidate_sha)
            selection = gitops.select_builds(changes, images, common)
            base_commit = self._commit_info(cache, base)
        except gitops.GitError as exc:
            session["phase"] = PHASE_FULL
            session["analysis"] = snapshot(
                "full",
                "diff-failed",
                "无法计算基准到候选提交的目录变化：%s" % exc,
                bases=bases,
                selection=gitops.full_build_selection(
                    images, common, "目录变化计算失败"
                ),
            )
            self._event(session, "analysis", session["analysis"]["reason"])
            return

        session["phase"] = PHASE_READY
        session["analysis"] = snapshot(
            "ready",
            "confirmed",
            "唯一合并基准 %s" % base[:8],
            bases=bases,
            base=base,
            base_commit=base_commit,
            changes=changes,
            selection=selection,
        )
        self._event(
            session,
            "analysis",
            "确认唯一合并基准 %s；%s" % (base[:8], selection["summary"]),
        )
