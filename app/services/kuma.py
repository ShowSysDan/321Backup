"""
Uptime Kuma push monitor.

``push(app, "up"|"down", msg)`` sends ``GET <KUMA_PUSH_URL>?status=..&msg=..&ping=..``
(stdlib urllib). It never raises and never takes longer than PUSH_DEADLINE
seconds: the request runs in a short-lived thread, and a server that answers
slowly or drips its response is abandoned (OPS-3), so the job worker, the
heartbeat and the watchdog can never hang on Kuma. While an abandoned request is
still hanging, further pushes are skipped rather than piling up threads. Any status/msg/ping already in the configured URL
(Kuma's UI shows the URL with ``?status=up&msg=OK&ping=``) is replaced, other
query parameters are kept. The push URL contains the monitor token, so it is
never logged — only its host.

``health(app)`` is the single source of truth for UP/DOWN. Both the
heartbeat (scheduler, every KUMA_HEARTBEAT_MINUTES) and the push at the end of
every sync/scrub/verify/restore job (``push_after_job``, called by
jobs._finish) send ``health()``'s status — a job push only adds the job's
result to the message. So Kuma never flaps (a skipped sync cannot report UP
while backups are broken; a failed manual restore cannot report DOWN that the
next heartbeat takes back). health() is DOWN when:

  * the newest source night on headset is invalid/not eligible, or the newest
    eligible night is older than 30 h (the 02:00 refresh stopped). A night
    being checked right now is not "invalid" (the message says "checking <night>");
  * a sync of the last scheduled daily run failed and that drive has not had a
    good sync since (an insert or manual sync that worked clears it);
  * the last verify restore failed;
  * a drive holds a CORRUPT copy that a sync could replace (the night is still
    on headset) or that a scrub found in the last CORRUPT_ALERT_DAYS days, or
    the last scrub of a drive failed with no good sync/scrub of it since;
  * no drive received a night within KUMA_STALE_HOURS;
  * the last sync of a drive failed (any trigger: a drive pulled mid-copy after an
    insert sync counts too) and it has not synced fine since;
  * anything in alerts.collect() marked ``down``: a drive removed too early and not
    yet repaired, a filesystem e2fsck could not fix, two copies of a drive in the
    dock, an identity conflict, a SMART error (overall FAILED, a failing attribute or
    self-test, pending sectors, rising uncorrectable errors, wear >= 95 %: health.py),
    a job running longer than JOB_STUCK_HOURS, a dead
    job runner or scheduler, today's 02:00 refresh failed or missing, an overdue
    daily sync, or a refresh hold older than 20 h.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timedelta

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 3            # per socket operation
PUSH_DEADLINE = 10             # whole push, from connect to the last byte read
MAX_HANGING = 2                # abandoned push threads still running before pushes are skipped
MSG_MAX = 250
SOURCE_STALE_HOURS = 30
DAILY_BATCH_WINDOW = timedelta(hours=1)   # sync jobs queued by one daily run
CORRUPT_ALERT_DAYS = 7                     # a corrupt copy nobody can replace stops alerting after this
_GOOD = ("ok", "warning")
_OWN_PARAMS = {"status", "msg", "ping"}


def _push_url(base: str, status: str, msg: str, ping_ms) -> str:
    parts = urllib.parse.urlsplit(base)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if k not in _OWN_PARAMS]
    ping = "" if ping_ms is None else str(int(round(float(ping_ms))))
    query += [("status", status), ("msg", msg), ("ping", ping)]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                    urllib.parse.urlencode(query), parts.fragment))


def push(app, status: str, msg: str, ping_ms=None) -> tuple[bool, str]:
    """Push one status to Kuma. Returns (ok, detail); never raises."""
    try:
        base = (app.config.get("KUMA_PUSH_URL") or "").strip() if app is not None else ""
        if not base:
            return False, "no Uptime Kuma push URL configured"
        status = "up" if status == "up" else "down"
        text = " ".join(str(msg or "").split())[:MSG_MAX] or ("OK" if status == "up" else "problem")
        url = _push_url(base, status, text, ping_ms)
        host = urllib.parse.urlsplit(base).hostname or "?"
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            return False, "push URL must be http(s)"
        version = app.config.get("APP_VERSION", "")
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": f"321Backup/{version}"})
        try:
            code, body = _request_with_deadline(req, host)
        except urllib.error.HTTPError as exc:
            body = getattr(exc, "body_text", "")
            detail = _kuma_msg(body) or ("redirect (not followed)" if 300 <= exc.code < 400 else "")
            logger.warning("kuma push to %s failed: HTTP %s %s", host, exc.code, detail)
            return False, f"HTTP {exc.code}" + (f": {detail}" if detail else "")
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            logger.warning("kuma push to %s failed: %s", host, reason)
            return False, f"cannot reach {host}: {reason}"
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("ok") is False:
            detail = _kuma_msg(body) or "rejected"
            logger.warning("kuma push to %s rejected: %s", host, detail)
            return False, f"Kuma rejected the push: {detail}"
        return True, f"pushed {status} to {host} (HTTP {code})"
    except Exception as exc:  # never raise into the caller
        logger.exception("kuma push failed")
        return False, f"push failed: {type(exc).__name__}: {exc}"


_hanging_lock = threading.Lock()
_hanging: list[threading.Thread] = []


class PushTimeout(OSError):
    pass


def _read_limited(resp, deadline: float, limit: int = 4096) -> bytes:
    """Read at most ``limit`` bytes, giving up at ``deadline`` (a dripping response)."""
    chunks, n = [], 0
    while n < limit:
        if time.monotonic() > deadline:
            raise PushTimeout(f"response still incomplete after {PUSH_DEADLINE} s")
        b = resp.read1(min(512, limit - n)) if hasattr(resp, "read1") else resp.read(limit - n)
        if not b:
            break
        chunks.append(b)
        n += len(b)
    return b"".join(chunks)


def _request_with_deadline(req, host: str, pool: list | None = None,
                           name: str = "kuma-push") -> tuple[int, str]:
    """(HTTP status, body) of ``req``, or an exception, within PUSH_DEADLINE seconds.
    ``pool`` holds the abandoned threads of one destination (ntfy keeps its own, so a
    hanging ntfy server never stops Kuma pushes, and the other way round)."""
    hanging = _hanging if pool is None else pool
    with _hanging_lock:
        hanging[:] = [t for t in hanging if t.is_alive()]
        if len(hanging) >= MAX_HANGING:
            raise PushTimeout(f"an earlier push to {host} is still waiting for an answer; skipped")
    result: dict = {}
    deadline = time.monotonic() + PUSH_DEADLINE

    def work():
        try:
            with _OPENER.open(req, timeout=TIMEOUT_SECONDS) as resp:
                result["body"] = _read_limited(resp, deadline).decode("utf-8", "replace")
                result["code"] = resp.status
        except BaseException as exc:          # handed to the caller
            if isinstance(exc, urllib.error.HTTPError):
                try:
                    exc.body_text = _read_limited(exc, deadline).decode("utf-8", "replace") if exc.fp else ""
                except Exception:
                    exc.body_text = ""
            result["exc"] = exc

    t = threading.Thread(target=work, daemon=True, name=name)
    t.start()
    t.join(PUSH_DEADLINE + 0.5)
    if t.is_alive():
        with _hanging_lock:
            hanging.append(t)
        raise PushTimeout(f"no complete answer within {PUSH_DEADLINE} s")
    if "exc" in result:
        raise result["exc"]
    return result["code"], result["body"]


def _kuma_msg(body: str) -> str:
    """Kuma's own JSON "msg" (e.g. "Monitor not found or not active."). Any other
    response body is never passed on: the push target is a server-side request, and
    echoing bodies would turn the Test button into a reader of internal pages."""
    try:
        data = json.loads(body)
    except ValueError:
        return ""
    if isinstance(data, dict):
        return " ".join(str(data.get("msg") or "").split())[:120]
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Kuma answers a push directly; a redirect is reported, never followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _night_age_hours(night) -> float:
    """Hours since the night's 02:00 (host local time) dump started."""
    started = datetime.combine(night, dtime(2, 0))
    return (datetime.now() - started).total_seconds() / 3600.0


def _newest_good_night():
    """Newest night with a good copy on any drive (None if none)."""
    from sqlalchemy import func
    from app import db
    from app.models import DriveNight
    return db.session.query(func.max(DriveNight.night)).filter(DriveNight.status == "ok").scalar()


def health(app) -> tuple[bool, str]:
    """Overall health for the heartbeat: (ok, one-line message). Needs an app context."""
    problems, notes = core_problems(app)
    try:
        from app.services import alerts
        for a in alerts.collect(app):
            if a.down and a.short not in problems:
                problems.append(a.short)
    except Exception as exc:
        logger.exception("alerts for health failed")
        problems.append(f"health check incomplete ({type(exc).__name__})")

    if problems:
        return False, "; ".join(problems)
    return True, "OK: " + ", ".join(notes) if notes else "OK"


def core_problems(app) -> tuple[list[str], list[str]]:
    """(problems, notes) of the backups themselves, without alerts.collect(): health()
    adds the alerts, ntfy.current_problems() uses both separately."""
    from app.models import DriveNight, Job, SourceNight
    from app.services import source

    problems: list[str] = []
    notes: list[str] = []

    # Source nights on headset.
    checking = source.checking_nights()      # before the rows, see there
    newest = (SourceNight.query.filter(SourceNight.present.is_(True))
              .order_by(SourceNight.night.desc()).first())
    eligible = source.eligible_nights(app)
    if newest is None:
        problems.append("no source nights on headset")
    else:
        # source.scan() catalogs a new or changed night as not valid until its check (a full
        # read of every dump, a minute or more) has finished: no problem while that check
        # really runs. One that crashed or was cancelled is reported at once.
        if (newest.night in checking and newest.checked_at is None
                and (newest.log_status == "done" or not app.config.get("REQUIRE_REFRESH_DONE", True))):
            notes.append(f"checking {newest.night.isoformat()}")
        elif newest.log_status != "running" and (not eligible or eligible[0].night != newest.night):
            why = "invalid" if not newest.valid else f"refresh {newest.log_status}"
            problems.append(f"newest source night {newest.night.isoformat()} {why}")
        if eligible:
            age = _night_age_hours(eligible[0].night)
            if age > SOURCE_STALE_HOURS:
                problems.append(f"newest good source night {eligible[0].night.isoformat()} is {age:.0f} h old")
            else:
                notes.append(f"source {eligible[0].night.isoformat()}")
        else:
            problems.append("no eligible source night")

    # Last scheduled daily sync run: a failure counts until that drive syncs fine again.
    last_daily = (Job.query.filter(Job.kind == "sync", Job.trigger == "schedule",
                                   Job.status.in_(("ok", "warning", "failed", "skipped")))
                  .order_by(Job.created_at.desc()).first())
    if last_daily is not None:
        batch = Job.query.filter(Job.kind == "sync", Job.trigger == "schedule",
                                 Job.created_at >= last_daily.created_at - DAILY_BATCH_WINDOW,
                                 Job.created_at <= last_daily.created_at).all()
        failed = [j for j in batch if j.status == "failed"
                  and not _fixed_since(j, ("sync",), _GOOD + ("skipped",))]
        if failed:
            names = ", ".join(sorted({j.drive.name if j.drive else f"#{j.id}" for j in failed}))
            problems.append(f"last daily sync failed ({names})")
            daily_failed_drives = {j.drive_id for j in failed}
        else:
            daily_failed_drives = set()
    else:
        daily_failed_drives = set()

    # Any trigger: the newest finished sync of each drive failed and nothing fixed it since.
    other_failed = []
    for (drive_id,) in Job.query.filter(Job.kind == "sync", Job.drive_id.isnot(None)) \
            .with_entities(Job.drive_id).distinct().all():
        if drive_id in daily_failed_drives:
            continue
        last = (Job.query.filter(Job.kind == "sync", Job.drive_id == drive_id,
                                 Job.status.in_(("ok", "warning", "failed", "skipped")))
                .order_by(Job.id.desc()).first())
        if last is not None and last.status == "failed" and not _fixed_since(last, ("sync",), _GOOD + ("skipped",)):
            other_failed.append(last.drive.name if last.drive else f"#{last.id}")
    if other_failed:
        problems.append(f"last sync failed ({', '.join(sorted(other_failed))})")

    # Last verify restore.
    last_verify = (Job.query.filter(Job.kind == "verify_restore",
                                    Job.status.in_(("ok", "warning", "failed", "skipped")))
                   .order_by(Job.finished_at.desc(), Job.id.desc()).first())
    if last_verify is not None and last_verify.status == "failed":
        problems.append(f"last verify restore failed (job #{last_verify.id})")

    # Corrupt copies and failed scrubs.
    eligible_nights = {sn.night for sn in eligible}
    recent = datetime.utcnow() - timedelta(days=CORRUPT_ALERT_DAYS)
    corrupt = [r for r in DriveNight.query.filter(DriveNight.status == "corrupt").all()
               if r.night in eligible_nights or (r.verified_at is not None and r.verified_at >= recent)]
    if corrupt:
        shown = ", ".join(f"{r.drive.name if r.drive else '?'} {r.night.isoformat()}"
                          for r in sorted(corrupt, key=lambda r: r.night, reverse=True)[:4])
        more = f" +{len(corrupt) - 4}" if len(corrupt) > 4 else ""
        problems.append(f"corrupt cop{'y' if len(corrupt) == 1 else 'ies'}: {shown}{more}")
    failed_scrubs = []
    for drive_id in {j.drive_id for j in Job.query.filter(Job.kind == "scrub", Job.drive_id.isnot(None))
                     .with_entities(Job.drive_id).all()}:
        last = (Job.query.filter(Job.kind == "scrub", Job.drive_id == drive_id,
                                 Job.status.in_(("ok", "warning", "failed")))
                .order_by(Job.created_at.desc(), Job.id.desc()).first())
        if last is not None and last.status == "failed" and not _fixed_since(last, ("sync", "scrub"), _GOOD):
            failed_scrubs.append(last.drive.name if last.drive else f"#{last.id}")
    if failed_scrubs:
        problems.append(f"last scrub failed ({', '.join(sorted(failed_scrubs))})")

    # Freshest copy on any drive.
    try:
        stale_h = int(app.config.get("KUMA_STALE_HOURS", 30))
    except (TypeError, ValueError):
        stale_h = 30
    newest_copy = (DriveNight.query.filter(DriveNight.status == "ok", DriveNight.copied_at.isnot(None))
                   .order_by(DriveNight.copied_at.desc()).first())
    if newest_copy is None:
        problems.append("no night has been copied to any drive")
    elif datetime.utcnow() - newest_copy.copied_at > timedelta(hours=stale_h):
        hours = (datetime.utcnow() - newest_copy.copied_at).total_seconds() / 3600
        problems.append(f"no drive received a night for {hours:.0f} h")
    else:
        # Nights are copied newest first, so the last one copied is often an older back-fill:
        # report the newest night held by any drive instead.
        newest_held = (_newest_good_night() or newest_copy.night)
        notes.append(f"newest copy {newest_held.isoformat()}")
    return problems, notes


def _fixed_since(job, kinds: tuple, statuses: tuple) -> bool:
    """A later job of ``kinds`` for the same drive ended in ``statuses``."""
    from app.models import Job
    if job.drive_id is None:
        return False
    return Job.query.filter(Job.kind.in_(kinds), Job.drive_id == job.drive_id,
                            Job.id > job.id, Job.status.in_(statuses)).first() is not None


def push_after_job(app, job) -> tuple[bool, str]:
    """Push at the end of a job: health()'s status, with the job's result in the message.
    No-op without a push URL. Never raises."""
    if not (app.config.get("KUMA_PUSH_URL") or "").strip():
        return False, "no Uptime Kuma push URL configured"
    try:
        ok, msg = health(app)
    except Exception as exc:
        logger.exception("health check failed")
        ok, msg = False, f"health check failed: {type(exc).__name__}"
    what = f"{job.kind} #{job.id} {job.status}"
    if job.status == "failed" and job.summary:
        what += f": {job.summary}"
    return push(app, "up" if ok else "down", f"{msg} | {what}")


def heartbeat(app) -> tuple[bool, str]:
    """Push current health. No-op (False, reason) when no push URL is set. Never raises."""
    if not (app.config.get("KUMA_PUSH_URL") or "").strip():
        return False, "no Uptime Kuma push URL configured"
    try:
        ok, msg = health(app)
    except Exception as exc:
        logger.exception("health check failed")
        ok, msg = False, f"health check failed: {type(exc).__name__}"
    return push(app, "up" if ok else "down", msg)


def test_push(app) -> dict:
    """Settings 'Test' button: push the current health now and report what happened."""
    try:
        ok_h, msg = health(app)
    except Exception as exc:
        logger.exception("health check failed")
        ok_h, msg = False, f"health check failed: {type(exc).__name__}"
    status = "up" if ok_h else "down"
    ok, detail = push(app, status, f"test: {msg}")
    return {"ok": ok, "message": detail, "status": status, "health": msg}
