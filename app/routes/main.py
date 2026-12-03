"""
HTML pages. No login (see app/routes/guard.py for the CSRF rule on /api).

Pages render server-side what they can and let per-page JS (static/js/*.js)
poll the JSON API for live parts. Every service call made while rendering is
wrapped by _safe(): a broken local PostgreSQL, an unreadable refresh log or a
missing dock must never turn a page into a 500 — the page shows the error
inline instead (`page_errors`).
"""
from __future__ import annotations

import logging

from flask import Blueprint, abort, current_app, render_template, request

from app import db
from app.models import Drive, DriveNight, Job, SourceNight
from app.routes._helpers import parse_night

logger = logging.getLogger(__name__)

main_bp = Blueprint("main", __name__)


def _app():
    return current_app._get_current_object()


def _safe(errors: list, label: str, fn, default=None):
    try:
        return fn()
    except Exception as exc:
        db.session.rollback()
        logger.warning("page section %s failed: %s", label, exc, exc_info=True)
        errors.append(f"{label}: {type(exc).__name__}: {exc}")
        return default


@main_bp.app_template_filter("fmt_bytes")
def fmt_bytes(n) -> str:
    """1536 → '1.5 KiB'; None → '—'."""
    if n is None or n == "":
        return "—"
    try:
        v = float(n)
    except Exception:            # also jinja2's Undefined: a filter must never fail a page
        return "—"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(v) < 1024 or unit == "TiB":
            return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{v:.1f} TiB"


@main_bp.app_template_filter("fmt_duration")
def fmt_duration(seconds) -> str:
    if seconds is None:
        return "—"
    try:
        s = int(seconds)
    except Exception:
        return "—"
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


@main_bp.app_template_filter("fmt_span")
def fmt_span(seconds, parts: int = 2) -> str:
    """281520 → '3 days 6 hours' (usage.human_duration)."""
    from app.services.usage import human_duration
    try:
        return human_duration(seconds, parts)
    except Exception:
        return "—"


def _hold(errors: list):
    from app.services import restore
    return _safe(errors, "Hold flag", lambda: restore.hold_status(_app()), None)


@main_bp.route("/")
def index():
    from app.routes.api import build_status
    errors: list = []
    status = _safe(errors, "Status", build_status, None)
    return render_template("index.html", status=status, page_errors=errors)


@main_bp.route("/drives")
def drives():
    from app.routes.api import drive_state, busy_ids
    errors: list = []
    busy = _safe(errors, "Job state", busy_ids, set())
    rows = _safe(errors, "Drives",
                 lambda: [drive_state(d, busy, include_usage=True)
                          for d in Drive.query.order_by(Drive.present.desc(), Drive.name).all()], [])
    return render_template("drives.html", drives=rows, page_errors=errors)


@main_bp.route("/drives/<int:drive_id>")
def drive_detail(drive_id: int):
    from app.routes.api import drive_state
    drive = db.session.get(Drive, drive_id)
    if drive is None:
        abort(404)
    errors: list = []
    # Built before anything can fail (a rollback expires the drive). It carries every key
    # drive_state adds, so the template still renders when only the basics are known.
    fallback = {**drive.to_dict(include_nights=True), "away_s": None, "long_away": False, "busy": False,
                "safe_to_remove": False, "reserve_bytes": None, "reserve_percent": None, "usage": None}
    d = _safe(errors, "Drive", lambda: drive_state(drive, include_nights=True, include_usage=True), None)
    if d is None:
        # Most often the track record failed: keep the live dock state without it.
        d = _safe(errors, "Drive (without track record)",
                  lambda: {**drive_state(drive, include_nights=True), "usage": None}, None)
    if d is None:
        d = fallback
    from app.services import usage
    visits = _safe(errors, "Presence history", lambda: usage.visit_history(drive_id, 30), [])
    recent_jobs = _safe(errors, "Jobs", lambda: [j.to_dict() for j in Job.query.filter(
        Job.drive_id == drive_id).order_by(Job.id.desc()).limit(15)], [])
    return render_template("drive_detail.html", drive=d, jobs=recent_jobs, visits=visits, page_errors=errors)


@main_bp.route("/nights")
def nights():
    from app.routes.api import nights_matrix
    errors: list = []
    matrix = _safe(errors, "Nights", nights_matrix, {"drives": [], "nights": []})
    return render_template("nights.html", matrix=matrix, page_errors=errors)


@main_bp.route("/nights/<night>")
def night_detail(night: str):
    nd = parse_night(night)
    if nd is None:
        abort(404)
    errors: list = []
    sn = _safe(errors, "Source night", lambda: SourceNight.query.filter(SourceNight.night == nd).first())
    copies = _safe(errors, "Drive copies", lambda: (
        DriveNight.query.join(Drive, Drive.id == DriveNight.drive_id)
        .filter(DriveNight.night == nd).order_by(Drive.name).all()), [])
    if sn is None and not copies and not errors:
        abort(404)
    choices = []
    if sn is not None and sn.present:
        choices.append({"value": "", "label": f"headset ({current_app.config.get('SOURCE_ROOT')})", "available": True,
                        "databases": sn.database_list})
    for dn in copies:
        avail = bool(dn.drive and dn.drive.present)
        choices.append({"value": str(dn.drive_id),
                        "label": f"{dn.drive.name} ({dn.status}{'' if avail else ', not in dock'})",
                        "available": avail and dn.status in ("ok", "corrupt"),
                        "databases": []})
    want = request.args.get("drive") or ""
    selected = None
    for c in choices:
        if c["value"] == want and c["available"]:
            selected = c["value"]
    if selected is None:
        selected = next((c["value"] for c in choices if c["available"]), None)
    return render_template("night_detail.html", night=nd.isoformat(),
                           source=sn.to_dict() if sn else None,
                           copies=[c.to_dict() | {"drive_name": c.drive.name,
                                                  "drive_present": bool(c.drive.present)}
                                   for c in copies],
                           choices=choices, selected=selected, page_errors=errors)


@main_bp.route("/restore")
def restore():
    errors: list = []
    hold = _hold(errors)
    drives = _safe(errors, "Drives", lambda: [
        {"id": d.id, "name": d.name, "present": bool(d.present)}
        for d in Drive.query.order_by(Drive.name).all()], [])
    return render_template("restore.html", hold=hold, drives=drives, page_errors=errors)


@main_bp.route("/verify")
def verify():
    from app.routes.api import verify_runs
    errors: list = []
    runs = _safe(errors, "Verify results", lambda: verify_runs(50), [])
    drives = _safe(errors, "Drives", lambda: [
        {"id": d.id, "name": d.name} for d in Drive.query.filter(Drive.present.is_(True))
        .order_by(Drive.name).all()], [])
    return render_template("verify.html", runs=runs, drives=drives, page_errors=errors)


@main_bp.route("/jobs")
def jobs():
    from app.routes.api import JOB_KINDS, JOB_STATUSES
    errors: list = []
    kind = request.args.get("kind") or ""
    status = request.args.get("status") or ""
    kind = kind if kind in JOB_KINDS else ""
    status = status if status in JOB_STATUSES else ""

    def load():
        q = Job.query
        if kind:
            q = q.filter(Job.kind == kind)
        if status:
            q = q.filter(Job.status == status)
        return [j.to_dict() for j in q.order_by(Job.id.desc()).limit(200)]

    rows = _safe(errors, "Jobs", load, [])
    return render_template("jobs.html", jobs=rows, kinds=JOB_KINDS, statuses=JOB_STATUSES,
                           kind=kind, status=status, page_errors=errors)


@main_bp.route("/jobs/<int:job_id>")
def job_detail(job_id: int):
    job = db.session.get(Job, job_id)
    if job is None:
        abort(404)
    return render_template("job_detail.html", job=job.to_dict(), page_errors=[])


@main_bp.route("/settings")
def settings():
    from app.services.settings_service import grouped_settings
    errors: list = []
    groups = _safe(errors, "Settings", grouped_settings, {})
    from app.services.settings_service import ENV_FILE_HINT
    return render_template("settings.html", setting_groups=groups, page_errors=errors,
                           env_file_hint=ENV_FILE_HINT)


@main_bp.route("/keys")
def keys():
    from app.services import drive_keys
    errors: list = []
    data = _safe(errors, "Keys", lambda: drive_keys.overview(_app()),
                 {"keystore": {}, "ready": False, "drives": [], "counts": {}, "prev_outstanding": []})
    return render_template("keys.html", keys=data, page_errors=errors)


@main_bp.app_errorhandler(404)
def not_found(_exc):
    if request.path.startswith("/api/"):
        from app.routes._helpers import err
        return err("not found", 404)
    return render_template("error.html", code=404, message="Page not found."), 404
