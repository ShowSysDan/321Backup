"""
Identify: make one dock bay's activity light blink slowly so a person can find
that SSD ("which one is Blue-1?", "which one is the blank SSD?").

The Blackmagic dock has no enclosure/SES interface, so its lights cannot be set
directly. Reading from a disk lights its bay, so the linux backend runs the
privileged helper's read-only ``identify`` verb: about IDENTIFY_ON_MS of
continuous O_DIRECT reads (light on), then IDENTIFY_OFF_MS of no I/O (light
off), repeated for IDENTIFY_SECONDS. The sim backend only records the state.

Rules:
  * One identify at a time across the whole dock: starting one stops the one
    before (two blinking bays would defeat the purpose).
  * Never in the way of a backup: a drive a job is using, waiting for, or that is
    mounted is refused ("<name> is copying right now ..."), and a running
    identify stops by itself when a job starts on that drive or mounts it
    (drive_manager.mounted, jobs.run_job_now), when the drive is queued for a job
    or leaves the dock (drive_manager poll), and at app shutdown.
  * The state is published (as "starting") before the helper is started, so a job,
    a mount or the Stop button that comes while the helper is still being checked
    stops it too; the busy check is repeated once the helper is running.
  * The helper prints "blinking" once its checks passed; a refusal before that
    is returned as a 409 with the helper's own message. A helper that fails later
    is kept in last_error() (shown on the dashboard) and logged as an event.
  * Requests are limited: while one start is in progress, or within
    MIN_START_INTERVAL of the last one, another start is answered 429, so the
    page cannot be flooded (each start holds a web thread for up to a few s).
  * Times use time.monotonic(), so a clock step cannot stretch a blink.
  * The helper runs in its own session (start_new_session=True) so that sudo
    relays our SIGTERM to it; the helper then kills its dd at once. The process
    is reaped by stop(), status() and every dock poll, so no zombie lingers for
    more than one poll interval and no thread is started.
  * The state is a module global: this relies on gunicorn running ONE worker
    (deploy/321backup.service: --workers 1), like the job runner does.
"""
from __future__ import annotations

import atexit
import logging
import select
import subprocess
import threading
import time
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

SECONDS_MIN, SECONDS_MAX = 1, 300
MS_MIN, MS_MAX = 100, 5000
START_CHECK_SECONDS = 1.5     # helper without a "blinking" line (tests): wait this long for a refusal
READY_TIMEOUT_SECONDS = 6.0   # real helper: it waits <= 3 s for its lock, then checks, then says "blinking"
STOP_WAIT_SECONDS = 3.0       # then SIGKILL sudo (the helper ends by itself within IDENTIFY_SECONDS)
MIN_START_INTERVAL = 2.0      # seconds between two starts (more is answered 429)
EVENT_INTERVAL = 60.0         # persist at most one DRIVE_IDENTIFY event per minute (the log gets all)
LAST_ERROR_SECONDS = 600      # how long a late helper failure stays on the dashboard

_lock = threading.Lock()
_state: dict | None = None    # the identify that is starting or running (see _public)
_last_error: tuple[float, str] | None = None
_last_start = -1e9            # time.monotonic() of the last accepted start
_last_event = -1e9            # time.monotonic() of the last persisted DRIVE_IDENTIFY event


class IdentifyError(Exception):
    """An identify request was refused. ``code`` is the HTTP status the API returns."""

    def __init__(self, message: str, code: int = 409):
        super().__init__(message)
        self.code = code


def _int_setting(app, key: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(app.config.get(key, default))
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def settings(app) -> tuple[int, int, int]:
    """(seconds, on_ms, off_ms) from the settings, clamped to the helper's bounds."""
    return (_int_setting(app, "IDENTIFY_SECONDS", 30, SECONDS_MIN, SECONDS_MAX),
            _int_setting(app, "IDENTIFY_ON_MS", 1000, MS_MIN, MS_MAX),
            _int_setting(app, "IDENTIFY_OFF_MS", 1000, MS_MIN, MS_MAX))


def _iso(dt) -> str | None:
    return dt.replace(microsecond=0).isoformat() + "Z" if dt else None


def _label(st: dict) -> str:
    who = st.get("drive_name") or st.get("dev_path") or st.get("device_key")
    return f"{who} (bay {st['bay']})" if st.get("bay") else str(who)


def _public(st: dict | None) -> dict | None:
    if st is None:
        return None
    left = max(0, int(round(st["deadline"] - time.monotonic())))
    return {"device_key": st["device_key"], "dev_path": st.get("dev_path"),
            "drive_id": st.get("drive_id"), "drive_name": st.get("drive_name"),
            "bay": st.get("bay"), "label": _label(st),
            "started_at": _iso(st["started_at"]), "until": _iso(st["until"]),
            "seconds": st["seconds"], "seconds_left": left,
            "on_ms": st["on_ms"], "off_ms": st["off_ms"], "client": st.get("client"),
            "starting": bool(st.get("starting"))}


# ── Process handling (never called with _lock held while waiting) ───────

def _finish(proc, wait: float) -> str:
    """Stop (if needed) and reap ``proc``. Returns the helper's last stderr line."""
    if proc is None:
        return ""
    if proc.poll() is None:
        try:
            proc.terminate()               # SIGTERM to sudo, which relays it to the helper
        except OSError:
            pass
    try:
        _out, err = proc.communicate(timeout=wait)
    except subprocess.TimeoutExpired:
        logger.warning("identify helper did not stop within %.0f s; killing sudo "
                       "(the helper ends by itself when its time is up)", wait)
        try:
            proc.kill()
        except OSError:
            pass
        try:
            _out, err = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            return ""
    except (OSError, ValueError):
        return ""
    lines = (err or "").strip().splitlines()
    return lines[-1] if lines else ""


def _reap_locked() -> tuple[dict | None, object]:
    """With _lock held: drop a state whose time is up or whose process ended.
    Returns (dropped state, process to reap outside the lock)."""
    global _state
    st = _state
    if st is None:
        return None, None
    if st.get("starting"):
        return None, None            # start_identify() still owns it
    proc = st.get("proc")
    ended = proc is not None and proc.poll() is not None
    expired = time.monotonic() >= st["deadline"]
    if not (ended or expired):
        return None, None
    _state = None
    return st, proc


def _after_reap(st: dict | None, proc) -> None:
    global _last_error
    if st is None:
        return
    rc = proc.returncode if proc is not None and proc.poll() is not None else None
    msg = _finish(proc, STOP_WAIT_SECONDS)
    if rc not in (None, 0, -15, 143):
        text = f"The light of {_label(st)} stopped blinking early: {msg or f'helper exit {rc}'}"
        _last_error = (time.monotonic(), text)
        try:
            from app.services.events import event
            event("WARNING", "DRIVE_IDENTIFY_FAILED", text, drive=st.get("drive_name"), dev=st.get("dev_path"))
        except Exception:
            logger.warning(text)


def _stop(reason: str) -> dict | None:
    """Stop whatever is blinking. Returns the stopped state (public form) or None."""
    global _state
    with _lock:
        st, _state = _state, None
        if st is not None:
            st["stopped"] = reason       # a start still in its check sees this
            proc = st.get("proc")
    if st is None:
        return None
    _finish(proc, STOP_WAIT_SECONDS)
    logger.info("identify of %s stopped: %s", _label(st), reason)
    return _public(st)


# ── Public API ───────────────────────────────────────────────────────────

def status() -> dict | None:
    """The identify that is running (public dict) or None. Reaps a finished one."""
    with _lock:
        dropped, proc = _reap_locked()
        cur = _public(_state)
    _after_reap(dropped, proc)
    return cur


def last_error() -> str | None:
    """Why the last blink ended early (shown on the dashboard for LAST_ERROR_SECONDS)."""
    e = _last_error
    if e is None or time.monotonic() - e[0] > LAST_ERROR_SECONDS:
        return None
    return e[1]


def clear_last_error() -> None:
    global _last_error
    _last_error = None


def active_key() -> str | None:
    st = _state
    return st["device_key"] if st is not None else None


def stop_identify(reason: str = "stopped from the web page") -> dict | None:
    return _stop(reason)


def stop_for_drive(drive_id: int | None, reason: str) -> bool:
    """Stop the identify if it is blinking this drive. Called before a job uses it."""
    st = _state
    if drive_id is None or st is None or st.get("drive_id") != drive_id:
        return False
    return _stop(reason) is not None


def stop_for_device(device_key: str | None, reason: str) -> bool:
    st = _state
    if not device_key or st is None or st.get("device_key") != device_key:
        return False
    return _stop(reason) is not None


def stop_for_job(job) -> None:
    """jobs.run_job_now: a job is starting; stop an identify of the disk it touches."""
    try:
        if job.drive_id is not None:
            stop_for_drive(job.drive_id, f"{job.kind} job #{job.id} started on it")
        if job.kind == "initialize":
            stop_for_device(job.params_dict.get("device_key"), f"initialize job #{job.id} started on it")
    except Exception:
        logger.exception("identify: stop for job failed")


def _initialize_targets(device_key: str) -> bool:
    """A queued or running initialize job is for this device."""
    from app.models import Job
    return any(j.params_dict.get("device_key") == device_key
               for j in Job.query.filter(Job.kind == "initialize", Job.status.in_(("queued", "running"))).all())


def check_poll(present_keys: set[str], busy_drive_ids: set[int]) -> None:
    """drive_manager poll: stop when the device left the dock, a job is queued for or
    using the drive, or an initialize job is queued for or running on the device;
    reap a finished helper."""
    st = _state
    if st is not None:
        if st["device_key"] not in present_keys:
            _stop("the device left the dock")
        elif st.get("drive_id") is not None and st["drive_id"] in busy_drive_ids:
            _stop("a job needs the drive")
        else:
            try:
                if _initialize_targets(st["device_key"]):
                    _stop("an initialize job needs the device")
            except Exception:
                logger.exception("identify: initialize check failed")
    status()


def shutdown() -> None:
    try:
        _stop("321Backup is stopping")
    except Exception:
        pass


atexit.register(shutdown)


def _busy_message(name: str, job) -> str:
    if job is None or job.kind == "sync":
        return f"{name} is copying right now — its light is already busy. Wait until the copy has finished."
    what = {"scrub": "being verified", "repair": "being repaired", "fsck": "having its filesystem checked",
            "verify_restore": "being used by a verify restore", "restore": "being restored from",
            "initialize": "being initialized"}.get(job.kind, f"in use by a {job.kind} job")
    return f"{name} is {what} right now — its light is already busy."


def _busy_reason(dev: dict, drive) -> str | None:
    """Why the device must not be read now, or None."""
    from app.models import Job
    from app.services import drive_manager, jobs
    name = drive.name if drive is not None else (dev.get("dev_path") or dev.get("key"))
    if drive is not None:
        running = Job.query.filter(Job.drive_id == drive.id, Job.status == "running").first()
        if running is not None:
            return _busy_message(name, running)
        queued = Job.query.filter(Job.drive_id == drive.id, Job.status == "queued").order_by(Job.id).first()
        if queued is not None:
            art = "an" if queued.kind[:1] in "aeiou" else "a"
            return f"{name} is waiting for {art} {queued.kind} job — it will be busy soon, so it is not blinked."
        if drive.id in jobs.busy_drive_ids() or drive_manager.is_mounted(drive):
            return _busy_message(name, None)
    if _initialize_targets(dev.get("key")):
        return f"{name} is being initialized right now — its light is already busy."
    if dev.get("busy") or dev.get("mounted"):
        return f"{name} is in use right now (mounted) — its light is already busy."
    return None


def _wait_ready(proc) -> None:
    """Wait until the helper says "blinking" (its checks passed), exits, or times out.
    A process without a stdout pipe (sim, tests) gets START_CHECK_SECONDS to refuse."""
    out = getattr(proc, "stdout", None)
    if out is None:
        try:
            proc.wait(timeout=START_CHECK_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        return
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise IdentifyError("the helper did not start blinking in time (the dock may be busy); "
                                "try again in a minute")
        try:
            ready, _w, _x = select.select([out], [], [], min(left, 0.25))
        except (OSError, ValueError):
            return
        if ready:
            line = out.readline()
            if line.strip() == "blinking" or line == "":
                return                      # ready, or EOF (the helper exited: checked below)
        elif proc.poll() is not None:
            return


def _drop_if(st: dict) -> None:
    global _state
    with _lock:
        if _state is st:
            _state = None


def start_identify(app, device_key: str, seconds: int | None = None, client: str | None = None) -> dict:
    """Blink the bay of the dock device ``device_key``. Returns status(); raises IdentifyError."""
    global _state, _last_error, _last_start, _last_event
    from app import db
    from app.models import Drive
    from app.services import drive_manager
    from app.services.drives import DriveError, get_backend
    from app.services.events import event

    secs, on_ms, off_ms = settings(app)
    if seconds is not None:
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not SECONDS_MIN <= seconds <= SECONDS_MAX:
            raise IdentifyError(f"seconds must be a whole number from {SECONDS_MIN} to {SECONDS_MAX}", 400)
        secs = seconds
    dev = next((d for d in drive_manager.current_devices() if d.get("key") == device_key), None)
    if dev is None:
        raise IdentifyError("that device is not in the dock (refresh the page)")
    if dev.get("kind") == "outside_dock":
        raise IdentifyError(f"{dev.get('dev_path')} is not on the pinned dock; it is not touched")
    drive = db.session.get(Drive, dev["drive_id"]) if dev.get("drive_id") else None
    why = _busy_reason(dev, drive)
    if why:
        raise IdentifyError(why)

    backend = get_backend(app)
    info = backend.find(device_key)
    if info is None:
        raise IdentifyError("that device just left the dock")

    now, mono = datetime.utcnow(), time.monotonic()
    st = {"device_key": device_key, "dev_path": dev.get("dev_path"),
          "drive_id": drive.id if drive is not None else None,
          "drive_name": drive.name if drive is not None else None,
          "bay": dev.get("bay") or (drive.bay if drive is not None else None),
          "started_at": now, "until": now + timedelta(seconds=secs), "deadline": mono + secs,
          "seconds": secs, "on_ms": on_ms, "off_ms": off_ms, "client": client,
          "proc": None, "starting": True}
    # Publish first (as "starting"), so a job, a mount or Stop during the helper's
    # checks finds it and stops it.
    with _lock:
        if _state is not None and _state.get("starting"):
            raise IdentifyError("another bay is just being asked to blink; try again in a few seconds", 429)
        if mono - _last_start < MIN_START_INTERVAL:
            raise IdentifyError("a blink was started a moment ago; try again in a few seconds", 429)
        _last_start = mono
        old, _state = _state, st
        _last_error = None
    if old is not None:
        _finish(old.get("proc"), STOP_WAIT_SECONDS)
        logger.info("identify of %s stopped: another bay was asked to blink", _label(old))

    def refused(msg: str):
        _drop_if(st)
        return IdentifyError(msg)

    try:
        proc = backend.identify_process(info, secs, on_ms, off_ms)
    except DriveError as exc:
        raise refused(f"cannot blink {dev.get('dev_path')}: {exc}") from exc
    except Exception:
        _drop_if(st)
        raise
    with _lock:
        st["proc"] = proc
        stopped = st.get("stopped")
    if stopped:
        _finish(proc, STOP_WAIT_SECONDS)
        raise IdentifyError(f"stopped before it started: {stopped}")
    if proc is not None:
        try:
            _wait_ready(proc)
        except IdentifyError as exc:
            _drop_if(st)
            _finish(proc, STOP_WAIT_SECONDS)
            raise IdentifyError(str(exc)) from None
        if proc.poll() is not None:
            rc = proc.returncode
            if rc != 0 and not st.get("stopped"):
                msg = _finish(proc, STOP_WAIT_SECONDS)
                raise refused(f"cannot blink {dev.get('dev_path')}: {msg or f'helper exit {rc}'}")
            # 0 within the check time: a very short run that already finished.
    # Something may have started on the drive while the helper was checked: look again.
    if not st.get("stopped"):
        db.session.expire_all()
        drive = db.session.get(Drive, drive.id) if drive is not None else None
        why = _busy_reason(dev, drive)
        if why:
            _stop(f"busy after start: {why}")
            raise IdentifyError(why)
    with _lock:
        stopped = st.get("stopped")
        st["starting"] = False
    if stopped:
        _finish(proc, STOP_WAIT_SECONDS)       # _stop() already did; this is a no-op then
        raise IdentifyError(f"stopped before it started: {stopped}")
    what = drive.name if drive is not None else f"{dev.get('kind') or 'device'} {dev.get('dev_path')}"
    persist = mono - _last_event >= EVENT_INTERVAL
    if persist:
        _last_event = mono
    event("INFO", "DRIVE_IDENTIFY",
          f"blinking the light of {what}" + (f" in bay {st['bay']}" if st["bay"] else "")
          + f" for {secs} s (requested from {client or '?'})", persist=persist,
          drive=st["drive_name"], dev=dev.get("dev_path"), client=client or "?")
    return status() or _public(st)
