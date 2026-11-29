"""Pre-release manifest receipts: validation, carry-over rule and publishing.

Domain vocabulary
-----------------
* **Active manifest** – the pre-release image list currently in effect.  It
  binds one candidate commit SHA to a complete set of image digests, and only
  changes atomically when a new receipt is published.
* **Receipt** – what the operator submits on a session page: the build
  receipt's commit SHA plus the sha256 digests that were actually built.  A
  receipt is only accepted for the session's pinned candidate commit.
* **Carry-over** – when no digest was built for an image, the digest from the
  active manifest may be reused, but only if the image's source directories
  *and* every common directory are identical between the active version's
  commit and the new candidate commit (addition/deletion, content and mode
  changes all count, so the comparison runs against git tree objects).

State machine for one submitted receipt
---------------------------------------
* ``complete``  – every image has a digest; it can publish immediately.
* ``comparing`` – some digests are missing and an active manifest exists; the
  receipt waits for the directory comparison.  Another, complete receipt can
  publish in the meantime.  Re-checking later always uses the *then* active
  version.
* ``published`` – the receipt (with carried-over digests filled in) became the
  new active manifest.
* ``blocked``   – re-checking against the then active version showed changed
  directories for at least one missing image; those images must be rebuilt.
  The active manifest is left untouched.
* ``rejected``  – could never be valid (first release with gaps, unknown
  commit / image, malformed digest, ...).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import gitops

_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SHA256_PREFIX = "sha256:"


class ReceiptError(ValueError):
    """Raised when a submitted receipt cannot be accepted at all."""


def normalize_commit(value: str) -> str:
    value = (value or "").strip().lower()
    if not _HEX40.fullmatch(value):
        raise ReceiptError("提交号必须是 40 位十六进制 SHA（构建回执上的完整提交号）")
    return value


def normalize_digest(value: str) -> str:
    """Accept a bare 64-hex digest or a ``sha256:`` reference; store bare hex."""
    value = (value or "").strip().lower()
    if value.startswith(_SHA256_PREFIX):
        value = value[len(_SHA256_PREFIX):]
    if not value:
        return ""
    if not _HEX64.fullmatch(value):
        raise ReceiptError("镜像摘要必须是 64 位十六进制 sha256（可带 sha256: 前缀）")
    return value


def parse_receipt_form(
    form: dict[str, str],
    image_names: list[str],
) -> tuple[str, dict[str, str]]:
    """Extract and normalize (commit, {image: digest}) from a submitted form.

    Empty digest fields mean "not built in this receipt" and are kept as empty
    strings rather than dropped, so the missing set is computed downstream.
    """
    commit = normalize_commit(form.get("commit", ""))
    digests: dict[str, str] = {}
    for name in image_names:
        digests[name] = normalize_digest(form.get("digest_%s" % name, ""))
    return commit, digests


@dataclass
class CarryOverVerdict:
    """Result of comparing one candidate against the active version."""

    reusable: dict[str, str] = field(default_factory=dict)
    rebuild: list[dict[str, str]] = field(default_factory=list)
    compared_against: str = ""

    @property
    def ok(self) -> bool:
        return not self.rebuild


def _image_dirs(image: dict) -> list[str]:
    return [d.rstrip("/") for d in image["dirs"]]


def evaluate_carry_over(
    repo_path,
    active_commit: str,
    candidate_commit: str,
    missing: list[str],
    images: list[dict],
    common_paths: list[str],
) -> CarryOverVerdict:
    """Decide which missing images may reuse the active version's digest.

    The comparison uses the sample repository's git trees directly.  For each
    missing image both its own source directories and every common directory
    must be identical; any addition, deletion, content or mode change forces a
    rebuild of that image.
    """
    active_entries = gitops.ls_tree_entries(repo_path, active_commit)
    candidate_entries = gitops.ls_tree_entries(repo_path, candidate_commit)

    verdict = CarryOverVerdict(compared_against=active_commit)
    images_by_name = {img["name"]: img for img in images}
    for name in missing:
        image = images_by_name[name]
        watched = _image_dirs(image) + list(common_paths)
        changed = [
            directory
            for directory in watched
            if gitops.directory_snapshot(active_entries, directory)
            != gitops.directory_snapshot(candidate_entries, directory)
        ]
        if changed:
            verdict.rebuild.append({"name": name, "changed_dirs": changed})
        else:
            verdict.reusable[name] = ""  # filled in by the caller
    return verdict


def build_receipt(
    *,
    session_id: str,
    pinned_candidate: str,
    submitted_commit: str,
    submitted_digests: dict[str, str],
    images: list[dict],
    common_paths: list[str],
    active: dict | None,
    repo_path,
) -> dict:
    """Validate a submitted receipt and produce the stored receipt record.

    The returned record is never published on its own: when its state is
    ``complete`` or a successful ``comparing`` re-check, the caller hands the
    assembled manifest to :func:`manifest_from_receipt`.
    """
    image_names = [img["name"] for img in images]

    unknown = sorted(set(submitted_digests) - set(image_names))
    if unknown:
        raise ReceiptError("回执包含未知镜像：%s" % ", ".join(unknown))

    if submitted_commit != pinned_candidate:
        raise ReceiptError(
            "只接收本会话固定候选提交 %s 的回执；收到的是 %s"
            % (pinned_candidate[:10], submitted_commit[:10])
        )

    provided = {name: digest for name, digest in submitted_digests.items() if digest}
    missing = [name for name in image_names if name not in provided]

    record = {
        "session_id": session_id,
        "commit": submitted_commit,
        "digests": dict(submitted_digests),
        "provided": sorted(provided),
        "missing": missing,
        "state": "",
        "detail": "",
        "rebuild": [],
        "compared_against": None,
        "carried_over": [],
    }

    if missing and active is None:
        record["state"] = "rejected"
        record["detail"] = "首发回执必须填齐全部镜像的 sha256 摘要"
        return record

    if not missing:
        record["state"] = "complete"
        record["detail"] = "全套摘要齐全，可直接发布"
        return record

    # Gaps with an active manifest: park the receipt until it is re-checked.
    record["state"] = "comparing"
    record["detail"] = (
        "缺少 %s 的回执，待与当前生效版本做目录树比对；"
        "在此期间其他齐全回执可以先行发布" % ", ".join(missing)
    )
    return record


def recheck_receipt(
    record: dict,
    *,
    active: dict | None,
    images: list[dict],
    common_paths: list[str],
    repo_path,
) -> dict:
    """Re-evaluate a ``comparing`` receipt against the *then* active version.

    Returns a new record (the input is not mutated).  On success the carried
    digests are filled in and the state becomes ``published``-ready; the caller
    still performs the atomic manifest swap.
    """
    updated = dict(record)
    updated["digests"] = dict(record["digests"])

    if active is None:
        updated.update(
            {
                "state": "rejected",
                "detail": "当前没有生效中的预发清单，缺件回执无法沿用摘要",
                "rebuild": [],
                "compared_against": None,
                "carried_over": [],
            }
        )
        return updated

    active_commit = active["commit"]
    missing = list(record["missing"])
    verdict = evaluate_carry_over(
        repo_path,
        active_commit,
        record["commit"],
        missing,
        images,
        common_paths,
    )

    updated["compared_against"] = active_commit
    if not verdict.ok:
        updated["state"] = "blocked"
        updated["rebuild"] = verdict.rebuild
        updated["detail"] = (
            "按生效版本 %s 重判：以下镜像的源码目录或公共目录有改动，"
            "需补建后再提交" % active_commit[:10]
        )
        return updated

    active_digests = active["digests"]
    carried: list[str] = []
    for name in missing:
        digest = active_digests.get(name, "")
        if not digest:
            # The active manifest itself lacks this digest: cannot carry over.
            updated["state"] = "blocked"
            updated["rebuild"] = [{"name": name, "changed_dirs": []}]
            updated["detail"] = "生效清单缺少镜像 %s 的摘要，无法沿用" % name
            return updated
        updated["digests"][name] = digest
        carried.append(name)

    updated["state"] = "published"
    updated["missing"] = []
    updated["carried_over"] = carried
    updated["rebuild"] = []
    updated["detail"] = (
        "按生效版本 %s 重判通过，沿用 %s 的当前摘要后发布"
        % (active_commit[:10], ", ".join(carried))
    )
    return updated


def manifest_from_receipt(
    record: dict,
    *,
    images: list[dict],
    source_session_id: str,
    now: str,
    previous: dict | None,
) -> dict:
    """Assemble the new active manifest from a publishable receipt."""
    digests = record["digests"]
    image_names = [img["name"] for img in images]
    absent = [name for name in image_names if not digests.get(name)]
    if absent:
        raise ReceiptError("发布前仍缺少镜像摘要：%s" % ", ".join(absent))

    serial = (previous["serial"] + 1) if previous else 1
    return {
        "serial": serial,
        "commit": record["commit"],
        "digests": {name: digests[name] for name in image_names},
        "source_session_id": source_session_id,
        "receipt_session_id": record["session_id"],
        "published_at": now,
        "carried_over": list(record.get("carried_over", [])),
    }
