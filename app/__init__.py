"""Flask application factory and routes."""

from __future__ import annotations

import os

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from . import gitops
from .config import MAX_DEPTH_LIMIT, Settings, load_settings
from .sampledata import ensure_sample_repo
from .store import (
    PHASE_LABELS,
    RECEIPT_STATE_LABELS,
    SessionError,
    SessionNotFound,
    Store,
    utcnow,
)


def create_app(settings: Settings | None = None) -> Flask:
    settings = settings or load_settings()
    app = Flask(__name__)
    app.config["SECRET_KEY"] = settings.secret_key
    app.config["SETTINGS"] = settings

    if os.environ.get("SEED_SAMPLE_REPO", "1") not in ("0", "false", "no"):
        ensure_sample_repo(settings.sample_repo)

    store = Store(settings)
    app.extensions["build_filter_store"] = store

    # -- helpers -------------------------------------------------------

    def get_session_or_404(session_id: str) -> dict:
        try:
            return store.get(session_id)
        except SessionNotFound:
            abort(404)

    @app.template_filter("dt")
    def format_dt(value: str | None) -> str:
        if not value:
            return "—"
        return value.replace("T", " ").replace("+00:00", " UTC")

    @app.template_filter("short")
    def short_sha(value: str | None) -> str:
        return (value or "—")[:10]

    @app.context_processor
    def inject_globals() -> dict:
        return {
            "settings": settings,
            "phase_labels": PHASE_LABELS,
            "receipt_state_labels": RECEIPT_STATE_LABELS,
            "max_depth_limit": MAX_DEPTH_LIMIT,
        }

    # -- pages ---------------------------------------------------------

    @app.get("/")
    def index():
        sessions = store.list()
        try:
            branches = gitops.list_remote_branches(settings.repo_url)
            branch_error = None
        except gitops.GitError as exc:
            branches = []
            branch_error = str(exc)
        return render_template(
            "index.html",
            sessions=sessions,
            branches=branches,
            branch_error=branch_error,
            active_manifest=store.load_active_manifest(),
        )

    @app.post("/sessions")
    def create_session_route():
        release_branch = request.form.get("release_branch", "").strip()
        candidate_branch = request.form.get("candidate_branch", "").strip()
        raw_depth = request.form.get("max_depth", "").strip()
        try:
            max_depth = int(raw_depth)
        except ValueError:
            flash("拉取深度上限必须是整数", "error")
            return redirect(url_for("index"))
        try:
            session = store.create_session(
                release_branch, candidate_branch, max_depth
            )
        except SessionError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        flash("已记录两端提交，可开始限深拉取", "success")
        return redirect(url_for("session_detail", session_id=session["id"]))

    @app.get("/sessions/<session_id>")
    def session_detail(session_id: str):
        get_session_or_404(session_id)
        session = store.view(session_id)
        return render_template(
            "session.html",
            session=session,
            active_manifest=store.load_active_manifest(),
        )

    @app.get("/sessions/<session_id>/status")
    def session_status(session_id: str):
        get_session_or_404(session_id)
        session = store.view(session_id)
        return render_template("_status.html", session=session)

    # -- actions -------------------------------------------------------

    def _action(session_id: str, func, success: str):
        try:
            func(session_id)
        except SessionNotFound:
            abort(404)
        except SessionError as exc:
            flash(str(exc), "error")
        else:
            flash(success, "success")
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<session_id>/fetch")
    def fetch_step_route(session_id: str):
        return _action(
            session_id,
            lambda sid: store.fetch_step(sid),
            "完成一步限深拉取",
        )

    @app.post("/sessions/<session_id>/pause")
    def pause_route(session_id: str):
        return _action(session_id, store.pause, "已暂停拉取")

    @app.post("/sessions/<session_id>/resume")
    def resume_route(session_id: str):
        return _action(session_id, store.resume, "已继续拉取，仍按记录的提交计算")

    @app.post("/sessions/<session_id>/analyze")
    def analyze_route(session_id: str):
        return _action(session_id, store.analyze, "已重新分析当前状态")

    @app.post("/sessions/<session_id>/advance")
    def advance_route(session_id: str):
        branch = request.form.get("branch", "").strip()
        file_path = request.form.get("file_path", "").strip()
        content = request.form.get("content", "")
        message = request.form.get("message", "").strip()
        try:
            result = store.advance_sample_branch(
                session_id, branch, file_path, content, message
            )
        except SessionNotFound:
            abort(404)
        except SessionError as exc:
            flash(str(exc), "error")
        else:
            advance = result["advance"]
            flash(
                "已在 %s 上提交 %s（%s）；本会话仍按记录提交计算"
                % (branch, advance["path"], advance["new_sha"][:8]),
                "success",
            )
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<session_id>/delete")
    def delete_route(session_id: str):
        get_session_or_404(session_id)
        store.delete(session_id)
        flash("已删除会话及其缓存仓库", "success")
        return redirect(url_for("index"))

    # -- pre-release manifest receipts -------------------------------------

    @app.post("/sessions/<session_id>/receipts")
    def submit_receipt_route(session_id: str):
        get_session_or_404(session_id)
        form = {key: request.form.get(key, "") for key in request.form.keys()}
        try:
            result = store.submit_receipt(session_id, form)
        except SessionNotFound:
            abort(404)
        except SessionError as exc:
            flash(str(exc), "error")
        else:
            receipt = result["receipt"]
            if result["manifest"] is not None:
                flash("发布成功：候选提交与全套摘要已一起生效（版本 #%d）"
                      % result["manifest"]["serial"], "success")
            else:
                flash(receipt["detail"], "success")
        return redirect(url_for("session_detail", session_id=session_id))

    @app.post("/sessions/<session_id>/receipts/<int:receipt_index>/recheck")
    def recheck_receipt_route(session_id: str, receipt_index: int):
        try:
            result = store.recheck_pending_receipt(session_id, receipt_index)
        except SessionNotFound:
            abort(404)
        except SessionError as exc:
            flash(str(exc), "error")
        else:
            receipt = result["receipt"]
            if result["manifest"] is not None:
                flash("重判通过并已发布（版本 #%d）：%s"
                      % (result["manifest"]["serial"], receipt["detail"]), "success")
            elif receipt["state"] == "blocked":
                names = "、".join(item["name"] for item in receipt["rebuild"])
                flash("重判未通过，需补建镜像：%s；生效中的清单保持不变" % names, "error")
            else:
                flash(receipt["detail"], "error")
        return redirect(url_for("session_detail", session_id=session_id))

    @app.get("/api/manifest")
    def api_manifest():
        return store.manifest_view()

    @app.get("/api/sessions/<session_id>")
    def api_session(session_id: str):
        get_session_or_404(session_id)
        session = store.view(session_id)
        return {
            "id": session["id"],
            "release_branch": session["release_branch"],
            "candidate_branch": session["candidate_branch"],
            "pinned": session["pinned"],
            "phase": session["phase"],
            "receipts": session.get("receipts", []),
            "active_manifest": store.load_active_manifest(),
        }

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "time": utcnow()}

    return app
