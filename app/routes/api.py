"""
JSON API (/api): dashboard status, dock devices, drives, nights, jobs, verify
results, recovery restore, the 02:00 refresh hold flag and the event feed.

Every state-changing request must be sent with Content-Type: application/json
(enforced for all of /api by app/routes/guard.py). Requests that start disk or
database work never do it inline: they queue a Job through jobs.submit() and
return {"job": job.to_dict()} with status 202; the job runner executes it.

Status codes: 400 bad input, 404 unknown id, 409 the request conflicts with
the current state (drive not in the dock, drive busy, name taken...).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request

from app import db
from app.models import Drive, DriveNight, Event, Job, JobLog, SourceNight, VerifyResult
from app.routes._helpers import DB_NAME_RE, DRIVE_NAME_RE, err, parse_night
from app.services import jobs

logger = logging.getLogger(__name__)

api_bp = Blueprint("api", __name__)

JOB_KINDS = ("sync", "scrub", "verify_restore", "restore", "initialize", "source_check", "eject",
             "repair", "fsck", "keys", "encrypt", "rekey", "erase")
JOB_STATUSES = ("queued", "running", "ok", "warning", "failed", "cancelled", "skipped")
_ACTIVE = ("queued", "running")
MAX_NOTES = 2000
MAX_REASON = 150
LOG_PAGE = 2000


# ── Small helpers ────────────────────────────────────────────────────────

def _app():
    return current_app._get_current_object()


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _int_arg(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(request.args.get(name, default))
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def _as_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _as_id(v) -> int | None:
    """Positive int from JSON/query input, else None (bools rejected)."""
    if isinstance(v, bool) or v is None or v == "":
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _job_response(job: Job):
    return jsonify({"job": job.to_dict()}), 202


def _iso(dt) -> str | None:
    return dt.isoformat() + "Z" if dt else None


def busy_ids() -> set[int]:
    """Drives referenced by queued/running jobs or held mounted by this process."""
    from app.services import drive_manager
    ids = set(jobs.busy_drive_ids())
    for d in Drive.query.filter(Drive.present.is_(True)).all():
        try:
            if drive_manager.is_mounted(d):
                ids.add(d.id)
        except Exception:
            pass
    return ids


def drive_state(drive: Drive, busy: set[int] | None = None, include_nights: bool = False,
                include_usage: bool = False) -> dict:
    """Drive.to_dict() plus live dock state (busy / safe to remove / reserve), and with
    ``include_usage`` its presence history and track record (usage.drive_record)."""
    from app.services import drive_manager, usage
    busy = busy_ids() if busy is None else busy
    d = drive.to_dict(include_nights=include_nights)
    d["away_s"] = usage.away_seconds(drive)
    d["long_away"] = usage.long_away(current_app, drive)
    if include_usage:
        d["usage"] = usage.drive_record(drive, recent_failures=10 if include_nights else 0)
    d["busy"] = drive.id in busy
    try:
        d["safe_to_remove"] = bool(drive.present) and drive_manager.safe_to_remove(drive)
    except Exception:
        d["safe_to_remove"] = bool(drive.present) and not d["busy"]
    cap = drive.capacity_bytes or 0
    try:
        pct = int(current_app.config.get("RESERVE_PERCENT", 10))
    except (TypeError, ValueError):
        pct = 10
    d["reserve_bytes"] = cap * pct // 100 if cap else None
    d["reserve_percent"] = pct
    return d


def devices_snapshot(busy: set[int] | None = None) -> list[dict]:
    """drive_manager.current_devices() with the matching Drive (if any) attached, and
    "identifying" (its bay light is blinking right now)."""
    from app.services import drive_manager, health, identify
    busy = busy_ids() if busy is None else busy
    blinking = (identify.status() or {}).get("device_key")
    out = []
    for dev in drive_manager.current_devices():
        dev = dict(dev)
        dev["identifying"] = dev.get("key") == blinking
        dev["drive"] = None
        # SMART summary: the registered drive's newest reading, else a manual read of this disk.
        dev["smart"] = health.device_summary(dev)
        if dev.get("drive_id"):
            drive = db.session.get(Drive, dev["drive_id"])
            if drive is not None and dev.get("kind") == "drive":
                dev["smart"] = drive.smart_dict()
            if drive is not None:
                dev["drive"] = drive_state(drive, busy)
                if dev["drive"]["busy"]:
                    dev["busy"] = True
                    dev["safe_to_remove"] = False
        out.append(dev)
    out.sort(key=lambda d: (str(d.get("bay") or "~"), str(d.get("dev_path") or "")))
    return out


def _section(errors: dict, name: str, fn, default=None):
    """Run one part of the status; record its error instead of failing the whole page."""
    try:
        return fn()
    except Exception as exc:  # broken PG, missing dock, unreadable log...
        db.session.rollback()
        logger.warning("status section %s failed: %s", name, exc, exc_info=True)
        errors[name] = f"{type(exc).__name__}: {exc}"
        return default


def _current_job_info() -> dict | None:
    jid = jobs.current_job_id()
    job = db.session.get(Job, jid) if jid else None
    if job is None:
        job = Job.query.filter(Job.status == "running").order_by(Job.started_at.desc()).first()
    if job is None:
        return None
    d = job.to_dict()
    lines = (JobLog.query.filter(JobLog.job_id == job.id).order_by(JobLog.id.desc()).limit(8).all())
    d["log"] = [ln.to_dict() for ln in reversed(lines)]
    return d


def _last_verify_info() -> dict | None:
    job = (Job.query.filter(Job.kind == "verify_restore", Job.status.notin_(_ACTIVE))
           .order_by(Job.id.desc()).first())
    if job is None:
        return None
    results = VerifyResult.query.filter(VerifyResult.job_id == job.id).all()
    return {"job": job.to_dict(), "databases": len(results),
            "ok": sum(1 for r in results if r.ok),
            "night": job.night.isoformat() if job.night else (
                results[0].night.isoformat() if results and results[0].night else None)}


def build_status() -> dict:
    """Everything the dashboard shows. Each section fails independently into `errors`."""
    app = _app()
    errors: dict[str, str] = {}
    busy = _section(errors, "busy", busy_ids, set())

    def health():
        from app.services import kuma
        ok, msg = kuma.health(app)
        return {"ok": bool(ok), "message": msg}

    def hold():
        from app.services import restore
        return restore.hold_status(app)

    def next_runs():
        from app.services import scheduler
        return scheduler.next_runs()

    def latest_source():
        sn = SourceNight.query.order_by(SourceNight.night.desc()).first()
        return sn.to_dict() if sn else None

    def drives():
        return [drive_state(d, busy) for d in Drive.query.order_by(Drive.name).all()]

    def queued():
        return [j.to_dict() for j in Job.query.filter(Job.status == "queued").order_by(Job.id).limit(10)]

    def events():
        return [e.to_dict() for e in Event.query.order_by(Event.id.desc()).limit(15)]

    def alerts():
        from app.services.alerts import current_alerts
        return current_alerts(app)

    def identify():
        from app.services import identify as ident
        return ident.status()

    def identify_error():
        from app.services import identify as ident
        return ident.last_error()

    return {
        "now": _iso(datetime.utcnow()),
        "version": app.config.get("APP_VERSION"),
        "health": _section(errors, "health", health),
        "hold": _section(errors, "hold", hold),
        "devices": _section(errors, "devices", lambda: devices_snapshot(busy), []),
        "drives": _section(errors, "drives", drives, []),
        "current_job": _section(errors, "current_job", _current_job_info),
        "queued_jobs": _section(errors, "queued_jobs", queued, []),
        "latest_source": _section(errors, "latest_source", latest_source),
        "last_verify": _section(errors, "last_verify", _last_verify_info),
        "next_runs": _section(errors, "next_runs", next_runs, {}),
        "events": _section(errors, "events", events, []),
        "alerts": _section(errors, "alerts", alerts, []),
        "identify": _section(errors, "identify", identify),
        "identify_error": _section(errors, "identify_error", identify_error),
        "errors": errors,
    }


def nights_matrix() -> dict:
    """Union of source nights and drive nights → per-night presence on headset and each drive."""
    drives = Drive.query.order_by(Drive.name).all()
    rows: dict = {}
    for sn in SourceNight.query.all():
        rows.setdefault(sn.night, {"source": None, "drives": {}})["source"] = sn.to_dict()
    for dn in DriveNight.query.all():
        rows.setdefault(dn.night, {"source": None, "drives": {}})["drives"][str(dn.drive_id)] = dn.to_dict()
    nights = []
    for night in sorted(rows, reverse=True):
        r = rows[night]
        src = r["source"]
        sizes = [v.get("size_bytes") for v in r["drives"].values() if v.get("size_bytes")]
        nights.append({
            "night": night.isoformat(),
            "source": src,
            "on_headset": bool(src and src.get("present")),
            "drives": r["drives"],
            "size_bytes": (src or {}).get("size_bytes") or (max(sizes) if sizes else None),
            "databases": (src or {}).get("databases") or [],
            "copies_ok": sum(1 for v in r["drives"].values() if v.get("status") == "ok"),
        })
    return {"drives": [{"id": d.id, "name": d.name, "present": bool(d.present)} for d in drives],
            "nights": nights}


def verify_runs(limit: int = 30) -> list[dict]:
    """VerifyResult rows grouped by job, newest job first."""
    job_ids = [r[0] for r in (db.session.query(VerifyResult.job_id)
                              .group_by(VerifyResult.job_id)
                              .order_by(db.func.max(VerifyResult.id).desc()).limit(limit).all())]
    runs = []
    for jid in job_ids:
        q = VerifyResult.query.filter(VerifyResult.job_id.is_(None) if jid is None
                                      else VerifyResult.job_id == jid)
        results = [r.to_dict() for r in q.order_by(VerifyResult.database).all()]
        job = db.session.get(Job, jid) if jid else None
        runs.append({
            "job": job.to_dict() if job else None,
            "night": results[0]["night"] if results else None,
            "drive_name": results[0]["drive_name"] if results else None,
            "ok": all(r["ok"] for r in results) if results else False,
            "results": results,
        })
    return runs


def _get_drive(drive_id: int):
    drive = db.session.get(Drive, drive_id)
    if drive is None:
        return None, err(f"drive #{drive_id} not found", 404)
    return drive, None


# ── Status / devices / events ────────────────────────────────────────────

@api_bp.route("/status", methods=["GET"])
def status():
    return jsonify(build_status())


@api_bp.route("/devices", methods=["GET"])
def devices():
    from app.services import identify
    try:
        return jsonify({"devices": devices_snapshot(), "identify": identify.status()})
    except Exception as exc:
        logger.exception("devices snapshot failed")
        return err(f"cannot read the dock: {exc}", 500)


@api_bp.route("/events", methods=["GET"])
def events():
    limit = _int_arg("limit", 50, 1, 500)
    rows = Event.query.order_by(Event.id.desc()).limit(limit).all()
    return jsonify({"events": [e.to_dict() for e in rows]})


# ── Drives ───────────────────────────────────────────────────────────────

@api_bp.route("/drives", methods=["GET"])
def list_drives():
    busy = busy_ids()
    return jsonify({"drives": [drive_state(d, busy) for d in Drive.query.order_by(Drive.name).all()]})


@api_bp.route("/drives/<int:drive_id>", methods=["GET"])
def get_drive(drive_id: int):
    drive, e = _get_drive(drive_id)
    if e:
        return e
    return jsonify({"drive": drive_state(drive, include_nights=True, include_usage=True)})


@api_bp.route("/drives/<int:drive_id>/history", methods=["GET"])
def drive_history(drive_id: int):
    """Presence history (each stay in the dock) and track record of one drive."""
    from app.services import usage
    drive, e = _get_drive(drive_id)
    if e:
        return e
    try:
        limit = max(1, min(500, int(request.args.get("limit", 50))))
    except (TypeError, ValueError):
        limit = 50
    return jsonify({"drive_id": drive.id, "name": drive.name, "record": usage.drive_record(drive),
                    "visits": usage.visit_history(drive.id, limit)})


@api_bp.route("/drives/<int:drive_id>", methods=["PATCH"])
def patch_drive(drive_id: int):
    drive, e = _get_drive(drive_id)
    if e:
        return e
    body = _body()
    changed = []
    if "name" in body:
        name = str(body.get("name") or "").strip()
        if not DRIVE_NAME_RE.match(name):
            return err("Name must be 1-12 characters: letters, digits, _ or -")
        if name != drive.name:
            other = Drive.query.filter(Drive.name == name, Drive.id != drive.id).first()
            if other is not None:
                return err(f"a drive named {name!r} already exists", 409)
            old = drive.name
            drive.name = name
            changed.append(f"name {old} → {name}")
    if "notes" in body:
        notes = str(body.get("notes") or "")
        if len(notes) > MAX_NOTES:
            return err(f"notes are limited to {MAX_NOTES} characters")
        drive.notes = notes
        changed.append("notes")
    db.session.commit()
    if changed:
        from app.services.events import event
        event("INFO", "DRIVE_UPDATED", "; ".join(changed), drive=drive.name)
    return jsonify({"drive": drive_state(drive)})


def _start_drive_job(drive_id: int, kind: str, handler: str):
    drive, e = _get_drive(drive_id)
    if e:
        return e
    if not drive.present:
        return err(f"{drive.name} is not in the dock", 409)
    from app.services import drive_manager
    if drive_manager.held_by_request(drive):
        return err(f"{drive.name} is being read by the backup explorer (e.g. a CSV export); "
                   "try again when it has finished", 409)
    params = {"drive_id": drive.id}
    if kind == "scrub":                 # a manual scrub checks every night (run_scrub's defaults)
        params.update(nights=None, due_only=False)
    job = _submit_manual(kind, handler, drive, params)
    return _job_response(job)


def _weaker_than_manual(existing: Job, params: dict) -> bool:
    """Would ``existing`` (queued/running, same kind and drive) do less than the manual
    request? A scheduled/retry/insert sync keeps a prune hold that only a manual sync
    lifts; the scrub that sync queues checks only due nights (or a scrub listed nights)."""
    if existing.kind == "sync":
        return existing.trigger != "manual"
    if existing.kind == "scrub":
        have = existing.params_dict
        return (bool(have.get("due_only")) and not params.get("due_only")) or \
            (have.get("nights") is not None and params.get("nights") is None)
    return False


def _submit_manual(kind: str, handler: str, drive: Drive, params: dict) -> Job:
    """jobs.submit for an operator's request, without silently merging it into a queued
    or running job that would do less (see _weaker_than_manual)."""
    existing = (Job.query.filter(Job.kind == kind, Job.drive_id == drive.id,
                                 Job.status.in_(("queued", "running")))
                .order_by(Job.id.desc()).first())
    if existing is None or not _weaker_than_manual(existing, params):
        return jobs.submit(kind, handler, drive_id=drive.id, params=params, trigger="manual")
    if existing.status == "queued":
        merged = dict(existing.params_dict)
        merged.update(params)
        # Conditional on 'queued': the worker starts a job with the same kind of update,
        # so exactly one of the two wins and a job already running is never rewritten.
        with jobs._lock:
            n = (Job.query.filter(Job.id == existing.id, Job.status == "queued")
                 .update({"trigger": "manual", "params": json.dumps(merged, default=str)},
                         synchronize_session=False))
            db.session.commit()
        if n:
            job = db.session.get(Job, existing.id)
            db.session.refresh(job)
            job.deduped = True
            return job
    # Already running with the weaker behaviour: queue the manual one behind it.
    return jobs.submit(kind, handler, drive_id=drive.id, params=params, trigger="manual", dedupe="queued")


@api_bp.route("/drives/<int:drive_id>/sync", methods=["POST"])
def sync_drive(drive_id: int):
    return _start_drive_job(drive_id, "sync", "sync.run_sync")


@api_bp.route("/drives/<int:drive_id>/scrub", methods=["POST"])
def scrub_drive(drive_id: int):
    return _start_drive_job(drive_id, "scrub", "scrub.run_scrub")


@api_bp.route("/drives/<int:drive_id>/fsck", methods=["POST"])
def fsck_drive(drive_id: int):
    """'Check & repair filesystem': e2fsck -p on the unmounted drive (a job)."""
    drive, e = _get_drive(drive_id)
    if e:
        return e
    if not drive.present:
        return err(f"{drive.name} is not in the dock", 409)
    if drive.id in busy_ids():
        return err(f"{drive.name} is in use by a job; wait for it to finish or cancel it", 409)
    job = jobs.submit("fsck", "repair.run_fsck", drive_id=drive.id, params={"drive_id": drive.id},
                      trigger="manual")
    return _job_response(job)


@api_bp.route("/drives/<int:drive_id>/eject", methods=["POST"])
def eject_drive(drive_id: int):
    from app.services import drive_manager
    drive, e = _get_drive(drive_id)
    if e:
        return e
    if not drive.present:
        return err(f"{drive.name} is not in the dock", 409)
    if drive.id in busy_ids():
        return err(f"{drive.name} is in use by a job; cancel it or wait for it to finish", 409)
    ok, msg = drive_manager.eject(_app(), drive)
    if not ok:
        return err(msg, 409)
    return jsonify({"ok": True, "message": msg, "drive": drive_state(drive)})


@api_bp.route("/drives/<int:drive_id>", methods=["DELETE"])
def forget_drive(drive_id: int):
    from app.services.events import event
    drive, e = _get_drive(drive_id)
    if e:
        return e
    if drive.present:
        return err(f"{drive.name} is in the dock; remove it before forgetting it", 409)
    if drive.id in busy_ids():
        return err(f"{drive.name} is referenced by a queued or running job", 409)
    name = drive.name
    db.session.delete(drive)
    db.session.commit()
    event("WARNING", "DRIVE_FORGOTTEN", f"{name} and its night records were removed from the catalog",
          drive=name)
    return jsonify({"ok": True, "deleted": drive_id})


# ── Drive health (SMART) ────────────────────────────────────────────────

@api_bp.route("/drives/<int:drive_id>/health", methods=["GET"])
def drive_health(drive_id: int):
    """Newest SMART reading (with attributes), history points, forecast."""
    from app.services import health
    drive, e = _get_drive(drive_id)
    if e:
        return e
    days = _int_arg("days", health.KEEP_DAILY_DAYS, 1, 3650)
    return jsonify(health.history(_app(), drive, days=days))


@api_bp.route("/drives/<int:drive_id>/health/read", methods=["POST"])
def drive_health_read(drive_id: int):
    """Read SMART now (read-only, about a second). Refused while a job runs on the drive."""
    from app.services import health
    from app.services.drives import DriveError
    drive, e = _get_drive(drive_id)
    if e:
        return e
    try:
        snap = health.read_drive(_app(), drive.id, "manual")
    except health.HealthError as exc:
        return err(str(exc), exc.code)
    except DriveError as exc:
        return err(f"could not read SMART of {drive.name}: {exc}", 502)
    d = health.snapshot_dict(snap)
    return jsonify({"health": d, "summary": drive.smart_dict(),
                    "message": f"{drive.name}: SMART {d['verdict']} — {d['summary']}"})


@api_bp.route("/drives/<int:drive_id>/health/selftest", methods=["POST"])
def drive_health_selftest(drive_id: int):
    """Start the SSD's own short self-test (about 2 minutes, changes no data)."""
    from app.services import health
    drive, e = _get_drive(drive_id)
    if e:
        return e
    try:
        msg = health.start_selftest(_app(), drive.id)
    except health.HealthError as exc:
        return err(str(exc), exc.code)
    return jsonify({"ok": True, "message": msg})


@api_bp.route("/devices/health/read", methods=["POST"])
def device_health_read():
    """Read SMART of any dock disk ({"device_key"}): blank and foreign ones too (not
    stored unless it is a registered drive)."""
    from app.services import health
    from app.services.drives import DriveError
    key = _body().get("device_key")
    if not isinstance(key, str) or not key or len(key) > MAX_DEVICE_KEY:
        return err("device_key is required")
    try:
        res = health.read_device(_app(), key)
    except health.HealthError as exc:
        return err(str(exc), exc.code)
    except DriveError as exc:
        return err(f"could not read SMART: {exc}", 502)
    return jsonify({"health": res, "message": f"SMART {res.get('verdict')}: {res.get('summary')}"})


# ── Identify / "Which drive do I take?" ─────────────────────────────────

MAX_DEVICE_KEY = 512


@api_bp.route("/identify", methods=["GET"])
def identify_status():
    from app.services import identify
    return jsonify({"identify": identify.status(), "last_error": identify.last_error()})


@api_bp.route("/identify", methods=["POST"])
def identify_start():
    """Blink a bay's light (read-only): {"device_key": ...} or {"drive_id": ...}, optional
    "seconds" (1-300, default IDENTIFY_SECONDS). Stops any other identify first."""
    from app.services import drive_manager, identify
    body = _body()
    seconds = body.get("seconds")
    if seconds in (None, ""):
        seconds = None
    elif isinstance(seconds, bool) or not isinstance(seconds, int):
        return err(f"seconds must be a whole number from {identify.SECONDS_MIN} to {identify.SECONDS_MAX}")
    if body.get("drive_id") not in (None, ""):
        drive_id = _as_id(body.get("drive_id"))
        if drive_id is None:
            return err("invalid drive_id")
        drive, e = _get_drive(drive_id)
        if e:
            return e
        if not drive.present:
            return err(f"{drive.name} is not in the dock", 409)
        dev = next((d for d in drive_manager.current_devices() if d.get("drive_id") == drive.id), None)
        if dev is None:
            return err(f"{drive.name} is not in the last dock check; try again in a few seconds", 409)
        key = dev["key"]
    else:
        key = body.get("device_key")
        if not isinstance(key, str) or not key or len(key) > MAX_DEVICE_KEY:
            return err("device_key or drive_id is required")
    try:
        st = identify.start_identify(_app(), key, seconds=seconds, client=request.remote_addr)
    except identify.IdentifyError as exc:
        return err(str(exc), exc.code)
    return jsonify({"identify": st, "message": f"{st['label']} is blinking for {st['seconds']} s"})


@api_bp.route("/identify/stop", methods=["POST"])
def identify_stop():
    from app.services import identify
    stopped = identify.stop_identify(f"stopped from the web page by {request.remote_addr}")
    return jsonify({"ok": True, "stopped": stopped, "identify": None,
                    "message": f"{stopped['label']} stopped blinking" if stopped else "Nothing was blinking"})


@api_bp.route("/take-suggestion", methods=["GET"])
def take_suggestion():
    """Which drive to take off-site now, and why; or why no drive qualifies."""
    from app.services import take
    try:
        return jsonify(take.suggest(_app()))
    except Exception as exc:
        db.session.rollback()
        logger.exception("take suggestion failed")
        return err(f"cannot work out which drive to take: {exc}", 500)


# ── Devices: initialize ──────────────────────────────────────────────────

@api_bp.route("/devices/initialize", methods=["POST"])
def initialize_device():
    from app.services import drive_manager
    body = _body()
    key = str(body.get("device_key") or "")
    name = str(body.get("name") or "").strip()
    confirm = str(body.get("confirm") or "").strip()
    notes = str(body.get("notes") or "")
    if not key or len(key) > 512:
        return err("device_key is required")
    if not DRIVE_NAME_RE.match(name):
        return err("Name must be 1-12 characters: letters, digits, _ or -")
    if confirm != name:
        return err("Type the drive name again to confirm")
    if len(notes) > MAX_NOTES:
        return err(f"notes are limited to {MAX_NOTES} characters")
    if Drive.query.filter(Drive.name == name).first():
        return err(f"a drive named {name!r} already exists", 409)
    dev = next((d for d in drive_manager.current_devices() if d.get("key") == key), None)
    if dev is None:
        return err("that device is no longer in the dock", 409)
    kind = dev.get("kind")
    if kind == "drive":
        return err(f"{dev.get('dev_path')} is already 321Backup drive {dev.get('drive_name')}; "
                   "it cannot be re-initialized from here", 409)
    if kind in drive_manager.NO_INIT_KINDS:
        why = {"conflict": "its identity is in question (it carries the marker of a registered drive); "
                           "resolve that first",
               "duplicate": "another device in the dock carries the same filesystem; remove one first",
               "outside_dock": "it is not on the pinned dock"}.get(kind, kind)
        return err(f"{dev.get('dev_path')} cannot be initialized: {why}", 409)
    if dev.get("busy") or dev.get("mounted"):
        return err("that device is busy", 409)
    if kind != "blank":
        # The device holds data (another filesystem, partitions, or an unreadable 321B-*
        # drive). Erasing it needs an explicit force plus the device's identity typed out,
        # so the confirmation is about WHICH disk, not only the new name.
        what = "serial" if dev.get("serial") else "device path"
        ident = dev.get("serial") or dev.get("dev_path") or key
        if body.get("force") is not True:
            return err(f"{dev.get('dev_path')} is not blank ({kind}); erasing it requires force", 409)
        if str(body.get("confirm_device") or "").strip() != ident:
            return err(f"Type the device's {what} ({ident}) to confirm erasing it")
    for j in Job.query.filter(Job.kind == "initialize", Job.status.in_(_ACTIVE)).all():
        if j.params_dict.get("device_key") == key:
            return err(f"job #{j.id} is already initializing that device", 409)
    expect = {"serial": dev.get("serial") or "", "size_bytes": int(dev.get("size_bytes") or 0),
              "dev_path": dev.get("dev_path") or "",
              "fs_uuid": dev.get("fs_uuid") or "", "model": dev.get("model") or "", "kind": kind}
    params = {"device_key": key, "name": name, "notes": notes,
              # A 321-labelled device the poller could not identify (unreadable marker, or
              # another installation's drive) can only be re-initialized with force
              # (confirmed above). The job re-checks that the device is still exactly the
              # one confirmed here (``expect``: serial, size, /dev path, filesystem, kind).
              "force": kind in ("unrecognized", "adoptable"), "expect": expect,
              # Only after the serial was typed may the helper erase a disk that is not
              # completely empty; a "blank" one is re-checked as root first.
              "erase_foreign": kind != "blank"}
    job = jobs.submit("initialize", "drive_manager.run_initialize", params=params,
                      trigger="manual", dedupe=False)
    return _job_response(job)


@api_bp.route("/devices/adopt", methods=["POST"])
def adopt_device():
    """Register an 'adoptable' device (a valid 321Backup marker this installation does not
    know: another install, or a database restored from an old copy). Nothing on the drive
    is changed here; its marker is updated on the first mount."""
    from app.services import drive_manager
    from app.services.drives import get_backend
    from app.services.events import event
    body = _body()
    key = str(body.get("device_key") or "")
    name = str(body.get("name") or "").strip()
    if not DRIVE_NAME_RE.match(name):
        return err("Name must be 1-12 characters: letters, digits, _ or -")
    if str(body.get("confirm") or "").strip() != name:
        return err("Type the drive name again to confirm")
    if Drive.query.filter(Drive.name == name).first():
        return err(f"a drive named {name!r} already exists", 409)
    snap = next((d for d in drive_manager.current_devices() if d.get("key") == key), None)
    if snap is None or snap.get("kind") != "adoptable":
        return err("that device is not an unregistered 321Backup drive (refresh the page)", 409)
    dev = get_backend(_app()).find(key)
    marker = drive_manager.probed_marker(dev) if dev is not None else None
    if dev is None or marker is None or dev.fs_uuid != snap.get("fs_uuid") or dev.serial != snap.get("serial"):
        return err("that device changed or left the dock; nothing was adopted", 409)
    if Drive.query.filter(Drive.uuid == marker["uuid"]).first():
        return err("a drive with that marker is already registered", 409)
    drive = drive_manager.register_from_marker(dev, {**marker, "name": name},
                                               notes=f"Adopted on {datetime.utcnow():%Y-%m-%d} "
                                                     f"(marker name {marker.get('name')!r}).")
    db.session.commit()
    event("WARNING", "DRIVE_ADOPTED", f"{dev.dev_path} adopted as {name} by {request.remote_addr}; it is "
          "synced, checked and pruned like the other drives from now on", drive=name, serial=dev.serial)
    drive_manager.poll(_app())
    return jsonify({"ok": True, "drive": drive_state(db.session.get(Drive, drive.id))})


@api_bp.route("/devices/accept", methods=["POST"])
def accept_device():
    """Resolve an identity conflict: 'this device really is <drive>' (e.g. the drive was
    cloned onto a new SSD). Re-points the Drive to this filesystem and serial."""
    from app.services import drive_manager
    from app.services.drives import get_backend
    from app.services.events import event
    body = _body()
    key = str(body.get("device_key") or "")
    snap = next((d for d in drive_manager.current_devices() if d.get("key") == key), None)
    if snap is None or snap.get("kind") != "conflict" or not snap.get("drive_id"):
        return err("that device has no identity conflict to resolve (refresh the page)", 409)
    drive = db.session.get(Drive, snap["drive_id"])
    if drive is None:
        return err("the drive it claims to be no longer exists", 409)
    if str(body.get("confirm") or "").strip() != drive.name:
        return err(f"Type {drive.name} to confirm this device is that drive")
    dev = get_backend(_app()).find(key)
    if dev is None or dev.fs_uuid != snap.get("fs_uuid"):
        return err("that device changed or left the dock; nothing was changed", 409)
    others = [d for d in get_backend(_app()).list_devices()
              if d.key != key and drive.fs_uuid and d.fs_uuid == drive.fs_uuid]
    if others:
        return err(f"{drive.name} itself is in the dock as {others[0].dev_path}; remove one of the two first", 409)
    marker = drive_manager.probed_marker(dev)
    if snap.get("fs_uuid") != drive.fs_uuid and (marker is None or marker.get("uuid") != drive.uuid):
        return err("that device does not carry the marker of this drive", 409)
    old_fs, old_serial = drive.fs_uuid, drive.serial
    drive.fs_uuid, drive.serial = dev.fs_uuid, dev.serial or drive.serial
    drive.unsafe_removal_at = None
    from app.services import health
    if health._norm_serial(old_serial) != health._norm_serial(drive.serial):
        health.forget_summary(drive)          # another SSD: its SMART history starts fresh
    db.session.commit()
    event("WARNING", "DRIVE_IDENTITY_ACCEPTED",
          f"{dev.dev_path} accepted as {drive.name} by {request.remote_addr} (filesystem {old_fs} → {dev.fs_uuid}, "
          f"serial {old_serial or '-'} → {dev.serial or '-'}); its nights are re-checked", drive=drive.name)
    drive_manager.poll(_app())
    # Every night must be re-checked: never just the due ones of a scrub already queued.
    _submit_manual("scrub", "scrub.run_scrub", drive, {"drive_id": drive.id, "nights": None, "due_only": False})
    return jsonify({"ok": True, "drive": drive_state(drive)})


# ── Nights / source ──────────────────────────────────────────────────────

@api_bp.route("/nights", methods=["GET"])
def nights():
    return jsonify(nights_matrix())


@api_bp.route("/source/check", methods=["POST"])
def source_check():
    job = jobs.submit("source_check", "source.run_source_check", params={}, trigger="manual")
    return _job_response(job)


# ── Jobs ─────────────────────────────────────────────────────────────────

@api_bp.route("/jobs", methods=["GET"])
def list_jobs():
    limit = _int_arg("limit", 50, 1, 500)
    q = Job.query
    kind = request.args.get("kind") or ""
    status_f = request.args.get("status") or ""
    if kind:
        if kind not in JOB_KINDS:
            return err(f"unknown kind {kind!r}")
        q = q.filter(Job.kind == kind)
    if status_f:
        if status_f not in JOB_STATUSES:
            return err(f"unknown status {status_f!r}")
        q = q.filter(Job.status == status_f)
    drive_id = _as_id(request.args.get("drive_id"))
    if drive_id:
        q = q.filter(Job.drive_id == drive_id)
    rows = q.order_by(Job.id.desc()).limit(limit).all()
    return jsonify({"jobs": [j.to_dict() for j in rows]})


@api_bp.route("/jobs/<int:job_id>", methods=["GET"])
def get_job(job_id: int):
    job = db.session.get(Job, job_id)
    if job is None:
        return err(f"job #{job_id} not found", 404)
    after = _int_arg("after_log_id", 0, 0, 2 ** 62)
    lines = (JobLog.query.filter(JobLog.job_id == job.id, JobLog.id > after)
             .order_by(JobLog.id).limit(LOG_PAGE).all())
    last = lines[-1].id if lines else after
    return jsonify({"job": job.to_dict(), "log": [ln.to_dict() for ln in lines],
                    "last_log_id": last, "more": len(lines) == LOG_PAGE})


@api_bp.route("/jobs/<int:job_id>/cancel", methods=["POST"])
def cancel_job(job_id: int):
    job = db.session.get(Job, job_id)
    if job is None:
        return err(f"job #{job_id} not found", 404)
    if not jobs.cancel(job_id):
        return err(f"job #{job_id} has already finished", 409)
    db.session.expire_all()
    return jsonify({"job": db.session.get(Job, job_id).to_dict()})


# ── Verify ───────────────────────────────────────────────────────────────

@api_bp.route("/verify/run", methods=["POST"])
def verify_run():
    body = _body()
    params: dict = {}
    night = None
    drive_id = None
    if body.get("night"):
        night = parse_night(body.get("night"))
        if night is None:
            return err("night must be YYYY-MM-DD")
        params["night"] = night.isoformat()
    if body.get("drive_id") not in (None, ""):
        drive_id = _as_id(body.get("drive_id"))
        if drive_id is None:
            return err("invalid drive_id")
        drive, e = _get_drive(drive_id)
        if e:
            return e
        if not drive.present:
            return err(f"{drive.name} is not in the dock", 409)
        params["drive_id"] = drive_id
    job = jobs.submit("verify_restore", "restore.run_verify_restore", drive_id=drive_id, night=night,
                      params=params, trigger="manual")
    return _job_response(job)


@api_bp.route("/verify", methods=["GET"])
def verify_results():
    return jsonify({"runs": verify_runs(_int_arg("limit", 30, 1, 200))})


# ── Restore / hold ───────────────────────────────────────────────────────

@api_bp.route("/restore", methods=["POST"])
def restore():
    body = _body()
    source = body.get("source")
    if source not in ("headset", "drive"):
        return err("source must be 'headset' or 'drive'")
    night = parse_night(body.get("night"))
    if night is None:
        return err("night must be YYYY-MM-DD")
    mode = body.get("mode") or "suffix"
    if mode not in ("suffix", "replace"):
        return err("mode must be 'suffix' or 'replace'")
    if mode == "replace" and str(body.get("confirm") or "").strip() != "REPLACE":
        return err("Type REPLACE to confirm overwriting the local test databases")

    from app.services import restore as restore_svc
    from app.services import source as source_svc
    known: list[str] = []
    drive_id = None
    allow_unchecked = allow_untrusted = False
    if source == "headset":
        sn = SourceNight.query.filter(SourceNight.night == night).first()
        if sn is None or not sn.present:
            return err(f"night {night} is not on headset", 409)
        known = sn.database_list
        problem = restore_svc.headset_night_problem(_app(), night)
        if problem:
            # A damaged or still-running dump can leave a database half restored: only with
            # a second, typed confirmation (the night's date). Unchecked nights are checked
            # by the restore job itself before anything is restored.
            if str(body.get("confirm_unchecked") or "").strip() != night.isoformat():
                return _needs_confirm(f"{problem}. To restore it anyway, type the night's date "
                                      f"({night.isoformat()}) to confirm", "unchecked", night.isoformat())
            allow_unchecked = True
    else:
        drive_id = _as_id(body.get("drive_id"))
        if drive_id is None:
            return err("drive_id is required when restoring from a drive")
        drive, e = _get_drive(drive_id)
        if e:
            return e
        if not drive.present:
            return err(f"{drive.name} is not in the dock", 409)
        dn = DriveNight.query.filter(DriveNight.drive_id == drive.id, DriveNight.night == night).first()
        if dn is None or dn.status != "ok":
            return err(f"{drive.name} has no good copy of {night}", 409)
        sn = SourceNight.query.filter(SourceNight.night == night).first()
        known = sn.database_list if sn else []
        if str(body.get("confirm_untrusted") or "").strip() == drive.name:
            allow_untrusted = True
        elif not (dn.origin == "copied" and dn.manifest_sha256) and not (sn and source_svc.get_sums(sn)):
            # Found on the drive, never copied by this installation, and headset has nothing
            # to compare it with: the restore job would refuse it.
            return _needs_confirm(f"{drive.name}'s copy of {night} was not made by this installation and cannot "
                                  "be checked against headset (a forged or foreign copy would look the same). To "
                                  f"restore it anyway (globals.sql is then never applied), type {drive.name} "
                                  "to confirm", "untrusted", drive.name)

    databases = body.get("databases")
    if databases in (None, "", []):
        databases = None
    else:
        if not isinstance(databases, list) or not all(isinstance(d, str) for d in databases):
            return err("databases must be a list of names")
        bad = [d for d in databases if not DB_NAME_RE.match(d)]
        if bad:
            return err(f"invalid database name(s): {', '.join(bad)[:200]}")
        if known:
            unknown = [d for d in databases if d not in known]
            if unknown:
                return err(f"not in night {night}: {', '.join(unknown)[:200]}")
        databases = sorted(set(databases))

    params = {"source": source, "night": night.isoformat(), "drive_id": drive_id,
              "databases": databases, "mode": mode,
              "include_globals": _as_bool(body.get("include_globals")),
              "hold": _as_bool(body.get("hold")),
              "allow_unchecked": allow_unchecked, "allow_untrusted": allow_untrusted}
    job = jobs.submit("restore", "restore.run_restore", drive_id=drive_id, night=night,
                      params=params, trigger="manual", dedupe=False)
    return _job_response(job)


def _needs_confirm(message: str, what: str, text: str):
    """409 telling the Restore page to ask for a typed confirmation and send it back."""
    resp = jsonify({"error": message, "needs_confirm": what, "confirm_text": text})
    resp.status_code = 409
    return resp


@api_bp.route("/hold", methods=["GET"])
def get_hold():
    from app.services import restore as restore_svc
    try:
        return jsonify(restore_svc.hold_status(_app()))
    except Exception as exc:
        return err(f"cannot read the hold flag: {exc}", 500)


@api_bp.route("/hold", methods=["POST"])
def set_hold():
    from app.services import restore as restore_svc
    body = _body()
    if "on" not in body:
        return err("'on' (true/false) is required")
    on = _as_bool(body.get("on"))
    reason = " ".join(str(body.get("reason") or "").split())[:MAX_REASON]
    try:
        restore_svc.set_hold(_app(), on, reason or "held from the 321Backup UI")
        return jsonify(restore_svc.hold_status(_app()))
    except restore_svc.RestoreError as exc:
        return err(str(exc), 409)
    except Exception as exc:
        logger.exception("set_hold failed")
        return err(f"cannot change the hold flag: {exc}", 500)
