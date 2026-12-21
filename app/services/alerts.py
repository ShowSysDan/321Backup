"""
Problems that need a person, in one place.

``collect(app)`` returns a list of Alert. The banner at the top of every page
(base.html, via the context processor in app/__init__.py) shows them, the
dashboard status API returns them, and kuma.health() turns every alert with
``down=True`` into a DOWN reason (its short text). ntfy.check() sends every alert
with ``down=True`` or ``notify=True`` to the ntfy topic (critical alerts only).
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from app.services.drives.base import USB3_MBPS

logger = logging.getLogger(__name__)

HOLD_ALERT_HOURS = 20          # a hold this old turns Kuma DOWN (the refresh is skipped every night)


@dataclass
class Alert:
    level: str                 # "danger" | "warning"
    short: str                 # one phrase, used in the Kuma message
    message: str               # what happened and what to do, for the banner
    link: str | None = None
    down: bool = True          # counts against health
    notify: bool = False       # sent to ntfy although it does not count against health

    def to_dict(self) -> dict:
        return asdict(self)


def _fmt(dt) -> str:
    return f"{dt:%Y-%m-%d %H:%M} UTC" if dt else "?"


def collect(app) -> list[Alert]:
    from app.models import Drive
    from app.services import drive_manager, jobs, scheduler, watchdog

    out: list[Alert] = []

    err = jobs.runner_error()
    if err:
        out.append(Alert("danger", "job runner error", f"Job runner problem: {err}."))
    sp = scheduler.problem()
    if sp:
        out.append(Alert("danger", "scheduler problem", f"Scheduler problem: {sp}. The watchdog is restarting it."))

    from app.services import usage
    smart_on = bool(app.config.get("SMART_ENABLED", True))
    retry_max = usage._cfg_int(app, "SYNC_RETRY_MAX", 10, 1)
    for d in Drive.query.order_by(Drive.name).all():
        link = f"/drives/{d.id}"
        if not d.present and usage.long_away(app, d):
            out.append(Alert("warning", f"{d.name} away for {usage.human_duration(usage.away_seconds(d), 1)}",
                             f"{d.name} has not been in the dock for {usage.human_duration(usage.away_seconds(d))} "
                             f"(warning after {usage.away_warn_days(app)} days). Its newest night is "
                             f"{d.to_dict().get('newest_night') or 'unknown'}: bring it back so it catches up.",
                             link, down=False, notify=True))
        if (d.present and d.last_sync_status in ("partial", "failed") and d.sync_retry_at is None
                and (d.sync_retry_count or 0) >= retry_max):
            out.append(Alert("warning", f"{d.name} sync retries used up",
                             f"{d.name}: the sync ended {d.last_sync_status} {d.sync_retry_count} times in a row "
                             f"and automatic retries stopped ({(d.sync_retry_reason or '')[:200]}). Check the "
                             "drive's last sync job, then press Sync now.", link, down=False, notify=True))
        if d.unsafe_removal_at:
            if d.present:
                msg = (f"{d.name} was removed while it was not safe to remove ({d.unsafe_removal_detail or 'in use'}) "
                       f"at {_fmt(d.unsafe_removal_at)}. It is back in the dock and is being checked and repaired; "
                       "do not remove it until it shows SAFE TO REMOVE.")
            else:
                msg = (f"{d.name} was removed while it was not safe to remove ({d.unsafe_removal_detail or 'in use'}) "
                       f"at {_fmt(d.unsafe_removal_at)}. What it was writing is incomplete. Put it back in the dock: "
                       "321Backup checks the filesystem, re-verifies the affected nights and copies them again.")
            out.append(Alert("danger", f"{d.name} removed too early", msg, link))
        if d.fsck_problem:
            out.append(Alert("danger", f"{d.name} filesystem needs repair",
                             f"{d.fsck_problem}. See the recovery steps in docs/OPERATIONS.md.", link))
        if smart_on and d.smart_verdict == "fail":
            out.append(Alert("danger", f"{d.name} SSD failing (SMART)" if d.smart_passed is False
                             else f"{d.name} SMART error",
                             f"{d.name}: {d.smart_summary or 'SMART reports an error'}. Its backups are still "
                             "verified by checksums, but do not rely on it: replace this drive "
                             "(see \"Drive health\" in docs/OPERATIONS.md).", link))
        elif smart_on and d.smart_verdict == "warn":
            out.append(Alert("warning", f"{d.name} SMART warning",
                             f"{d.name}: {d.smart_summary or 'SMART reports a warning'}. "
                             "See \"Drive health\" in docs/OPERATIONS.md.", link, down=False))

    try:
        off = usage.offsite_problem(app)
    except Exception:
        logger.exception("off-site check failed")
        off = None
    if off:
        out.append(Alert("warning", off[0], off[1], "/drives", down=False, notify=True))

    # Only SSDs 321Backup uses or can use (not a USB stick elsewhere or a device outside
    # the pinned dock, which are ignored anyway).
    slow = [dev for dev in drive_manager.current_devices()
            if dev.get("kind") in ("drive", "duplicate", "blank")
            and dev.get("link_mbps") is not None and dev["link_mbps"] < USB3_MBPS]
    if slow:
        names = ", ".join(
            (f"bay {d['bay']}" if d.get("bay") else d.get("dev_path") or d.get("key") or "?")
            + (f" ({d['drive_name']})" if d.get("drive_name") else "") for d in slow)
        out.append(Alert("warning", "SSD connected at USB 2 speed",
                         f"{names}: the USB link runs at {min(d['link_mbps'] for d in slow)} Mbit/s (USB 2), so "
                         "copies, scrubs and encryption run at only about 20-35 MB/s. Connect the dock to a USB 3 "
                         "port (usually blue), with a USB 3 cable and no USB 2 hub in between.", "/", down=False))

    for dev in drive_manager.current_devices():
        kind = dev.get("kind")
        where = dev.get("dev_path") or dev.get("key")
        if kind == "duplicate":
            out.append(Alert("danger", f"two copies of {dev.get('drive_name') or 'a drive'} in the dock",
                             f"{where} and another device carry the same filesystem"
                             + (f" ({dev.get('drive_name')})" if dev.get("drive_name") else "")
                             + ". Neither is used until the copy is removed from the dock."))
        elif kind == "conflict":
            out.append(Alert("warning", f"identity conflict on {where}",
                             f"{where} carries the marker of {dev.get('drive_name') or 'a registered drive'} but is "
                             "not the disk recorded for it. It is not used. If it really is that drive (restored "
                             "onto a new SSD), confirm it on the dashboard; otherwise remove it.", "/"))
        elif kind == "adoptable":
            out.append(Alert("warning", f"unregistered 321Backup drive {where}",
                             f"{where} is a 321Backup drive ({dev.get('marker_name') or '?'}) this installation does not "
                             "know. It is not used until you adopt it on the dashboard.", "/", down=False))
        elif kind == "outside_dock":
            out.append(Alert("warning", f"{where} outside the pinned dock",
                             f"{where} is not on the pinned dock and is ignored: {dev.get('pin_problem')}.",
                             None, down=False))

    try:
        for j in watchdog.stuck_jobs(app):
            long_kind = j.kind in watchdog.LONG_JOB_KINDS
            hours = watchdog.LONG_JOB_HOURS if long_kind else watchdog.stuck_job_hours(app)
            advice = ("Check the drive's activity light and the job log before cancelling it on its job "
                      "page; do not restart 321backup while it runs (cryptsetup would stop mid-way)."
                      if long_kind else "It may be hung; cancel it on its job page or restart 321backup.")
            out.append(Alert("danger", f"job #{j.id} running for over {hours} h",
                             f"{j.kind} job #{j.id}" + (f" on {j.drive.name}" if j.drive else "")
                             + f" has been running since {_fmt(j.started_at)}. {advice}", f"/jobs/{j.id}"))
    except Exception:
        logger.exception("stuck job check failed")

    try:
        rp = watchdog.refresh_problem(app)
    except Exception:
        rp = None
    if rp:
        out.append(Alert("danger" if rp[0] == "ERROR" else "warning", rp[1].split(" (")[0], rp[1] + ".",
                         "/nights"))
    od = watchdog.daily_sync_overdue(app)
    if od:
        out.append(Alert("danger", od, f"The {od}. Is the scheduler running? A sync of each docked drive "
                                       "can be started from its page."))

    try:
        from app.services import restore
        hold = restore.hold_status(app)
    except Exception:
        hold = {"on": False}
    if hold.get("on") and hold.get("since"):
        try:
            since = datetime.fromisoformat(str(hold["since"]).rstrip("Z"))
        except ValueError:
            since = None
        if since and datetime.utcnow() - since > timedelta(hours=HOLD_ALERT_HOURS):
            hours = (datetime.utcnow() - since).total_seconds() / 3600
            out.append(Alert("warning", f"refresh hold set for {hours:.0f} h",
                             f"The 02:00 refresh has been held for {hours:.0f} h ({hold.get('reason') or 'no reason'}). "
                             "Release it on the dashboard when the recovery is finished."))

    try:
        from app.services import terminal
        tp = terminal.problem()
    except Exception:
        tp = None
    if tp:
        out.append(Alert("warning", "status readout over SSH is off", tp, "/settings", down=False))

    try:
        from app.services.install_check import install_problem
        hp = install_problem(app.config)
    except Exception:
        hp = None
    if hp:
        out.append(Alert("warning", "root files out of date: run sudo ./install.sh", hp, None, down=False))

    from app.services.settings_service import ENV_FILE_HINT
    stale = app.config.get("STALE_LOCKED_SETTINGS") or []
    if stale:
        out.append(Alert("warning", "settings moved to .env",
                         f"{', '.join(stale)} now come from {ENV_FILE_HINT} only; the values stored in the "
                         "database are ignored. Copy them to .env and restart 321backup.", "/settings", down=False))
    bad_env = app.config.get("INVALID_ENV_SETTINGS") or []
    if bad_env:
        out.append(Alert("warning", "invalid settings in .env",
                         f"{', '.join(bad_env)} in {ENV_FILE_HINT} could not be used and the default is in effect "
                         "(see the service log). Usually a comment on the same line as the setting: put comments "
                         "on their own line, then restart 321backup.", "/settings", down=False))

    if not app.config.get("FULL_READ_VERIFY", True):
        out.append(Alert("warning", "full-read verify is off",
                         "FULL_READ_VERIFY is off in .env: copies and scrubs on the SSDs no longer read every dump "
                         "end to end, so a truncated dump on a drive would not be noticed. Turn it back on unless "
                         "you are testing.", "/settings", down=False))

    mismatch = _hold_path_mismatch(hold)
    if mismatch:
        out.append(Alert("danger", "hold flag path not in the refresh script", mismatch, "/restore"))

    try:
        from app.services import syslog_service
        sp = syslog_service.problem()
    except Exception:
        sp = None
    if sp:
        out.append(Alert("warning", "syslog unreachable", sp, "/settings", down=False))
    try:
        from app.services import ntfy
        np_ = ntfy.problem() if ntfy.configured(app) else None
    except Exception:
        np_ = None
    if np_:
        out.append(Alert("warning", "ntfy unreachable", np_, "/settings", down=False))
    return out


def _hold_path_mismatch(hold: dict) -> str | None:
    """The refresh script checks a hold flag (it was patched), but not the one this app
    writes: a 'hold' would then silently not hold anything."""
    from app.services import restore
    if not hold or hold.get("script_patched") or not hold.get("path"):
        return None
    try:
        with open(restore.REFRESH_SCRIPT, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    if "hold-refresh" not in text and "321Backup" not in text and "321backup" not in text:
        return None                    # not patched at all: the Restore page says so
    return (f"{restore.REFRESH_SCRIPT} checks a 321Backup hold flag, but not {hold['path']} (HOLD_FLAG_PATH). "
            "A hold set here would not stop the 02:00 refresh. Make HOLD_FLAG_PATH and the path in the "
            "script the same (docs/SCRIPT_PATCH.md).")


def current_alerts(app) -> list[dict]:
    return [a.to_dict() for a in collect(app)]
