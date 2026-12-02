"""
Drive manager: everything between "a device is in the dock" and "a job has a
mounted 321Backup drive to work on".

Rules it enforces:

  * Drives stay UNMOUNTED except while a job is inside `mounted(app, drive)`,
    so any drive that is not busy is always safe to pull out.
  * poll() runs every few seconds on the scheduler thread. It is cheap: one
    list_devices() call and a handful of DB updates. Known drives are matched by
    filesystem UUID without mounting. Only a 321-labelled device with an
    unknown fs UUID is mounted (briefly) to read its marker, and never one a
    job is using or one being initialized.
  * A Drive turning present False→True emits DRIVE_INSERTED and (SYNC_ON_INSERT)
    queues a sync after INSERT_SETTLE_SECONDS. A drive disappearing emits
    DRIVE_REMOVED (WARNING, plus a job log line, if a job was using it).
  * Initializing a device (wipe + format) is a job (run_initialize) that
    refuses anything already carrying a 321Backup filesystem unless forced.

On disk, each drive carries a marker at <mount>/.321backup/drive.json:
    {"uuid", "name", "created_at", "app": "321Backup", "format": 1}
and its data under <mount>/321backup/nights/<YYYY-MM-DD>/.

The in-process registry `_mounted` (drive_id → mount record) together with
jobs.busy_drive_ids() is what keeps poll() and the job thread from stepping on
each other; every mount/unmount decision is taken while holding `_lock`.

Each mount record also counts its holders by kind: "job" (sync, scrub,
restore) or "request" (the backup explorer, from a web request thread). A job
never shares a mount with a request: it waits (up to MOUNT_WAIT_SECONDS) for
the explorer to let go, and the explorer refuses a drive a job holds. That
keeps sync's unmount → remount → re-hash cycle honest: it can never fall back
to re-reading fresh copies from the page cache because a request kept the
filesystem busy.

Paths on a drive are never trusted to be plain folders: drive_root(),
nights_dir() and night_dir() refuse symbolic links (and anything resolving
outside the mount), so a crafted SSD cannot make sync delete or write files
elsewhere on headset. The marker folder gets the same treatment.
"""
from __future__ import annotations

import json
import logging
import os
import stat
import threading
import time
import uuid as uuidlib
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterator

from app.routes._helpers import DRIVE_NAME_RE
from app.services.drives import get_backend
from app.services.drives.base import DeviceInfo, DriveError, fs_label_for

logger = logging.getLogger(__name__)

MARKER_DIR = ".321backup"
MARKER_FILE = "drive.json"
DATA_DIR = "321backup"
NIGHTS_DIR = "nights"
MARKER_FORMAT = 1
PROBE_RETRY_SECONDS = 300      # retry a probe whose mount failed at most this often
LAST_SEEN_RESOLUTION = timedelta(seconds=60)   # avoid a DB write on every poll
MOUNT_WAIT_SECONDS = 900       # how long a job waits for the explorer to release a drive
MOUNT_WAIT_POLL = 1.0
HOLDERS = ("job", "request")
_NO_MARKER = "no readable marker"


@dataclass
class _MountRec:
    drive_id: int
    path: str
    dev: DeviceInfo
    refcount: int = 1
    holders: dict = field(default_factory=dict)    # "job"|"request" → count


_lock = threading.RLock()                 # guards every mount/unmount decision + the state below
_poll_lock = threading.Lock()             # overlapping polls just skip
_mounted: dict[int, _MountRec] = {}       # drive_id → mount held by a job
_claimed: set[str] = set()                # device keys being initialized
_probe_cache: dict[str, tuple[str | None, float, str]] = {}   # probe key → (drive uuid|None, ts, detail)
_devices: list[dict] = []                 # last poll's snapshot for the UI


# ── Paths and marker ─────────────────────────────────────────────────────

def _safe_dirs(mount_path: str, parts: tuple[str, ...], create: bool) -> str:
    """<mount>/<parts...>, refusing symlinks and non-directories on the way.

    Every component is lstat'ed: a symbolic link (even one pointing back inside the
    drive) or a non-directory raises DriveError, and the result must resolve to
    exactly realpath(mount)/<parts...>. A missing component is created with
    ``create``; otherwise the (not existing) path is returned and callers find nothing
    there."""
    cur = mount_path
    for part in parts:
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if not create:
                return os.path.join(mount_path, *parts)
            os.mkdir(cur, 0o755)
            continue
        if stat.S_ISLNK(st.st_mode):
            raise DriveError(f"{cur} is a symbolic link; refusing to use this drive folder")
        if not stat.S_ISDIR(st.st_mode):
            raise DriveError(f"{cur} is not a directory")
    if os.path.realpath(cur) != os.path.join(os.path.realpath(mount_path), *parts):
        raise DriveError(f"{cur} resolves outside the drive; refusing to use it")
    return cur


def drive_root(mount_path: str, create: bool = False) -> str:
    """<mount>/321backup — nights live at <root>/nights/<YYYY-MM-DD>/.
    Raises DriveError if the folder is a symlink or not a directory."""
    return _safe_dirs(mount_path, (DATA_DIR,), create)


def nights_dir(mount_path: str, create: bool = False) -> str:
    """<mount>/321backup/nights (validated like drive_root)."""
    return _safe_dirs(mount_path, (DATA_DIR, NIGHTS_DIR), create)


def night_dir(mount_path: str, night) -> str:
    """<nights_dir>/<YYYY-MM-DD> for a date (or ISO string). The folder itself may be
    missing; if it exists it must be a real directory (DriveError otherwise)."""
    name = night if isinstance(night, str) else night.isoformat()
    path = os.path.join(nights_dir(mount_path), name)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return path
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise DriveError(f"{path} is not a plain directory; refusing to use it")
    return path


def _marker_path(mount_path: str) -> str:
    return os.path.join(mount_path, MARKER_DIR, MARKER_FILE)


def _is_symlink(path: str) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        return False


def read_marker(mount_path: str) -> dict | None:
    """The drive's marker dict, or None if missing/unreadable/not ours (a symlinked
    marker folder or file counts as missing)."""
    if _is_symlink(os.path.join(mount_path, MARKER_DIR)) or _is_symlink(_marker_path(mount_path)):
        return None
    try:
        with open(_marker_path(mount_path), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    u = data.get("uuid")
    if not isinstance(u, str):
        return None
    try:
        uuidlib.UUID(u)
    except ValueError:
        return None
    return data


def write_marker(mount_path: str, drive) -> None:
    """Write/refresh the marker for `drive` atomically (keeps the original created_at)."""
    old = read_marker(mount_path) or {}
    created = old.get("created_at") if old.get("uuid") == drive.uuid else None
    if not created:
        created = (drive.first_seen or datetime.utcnow()).replace(microsecond=0).isoformat() + "Z"
    data = {"uuid": drive.uuid, "name": drive.name, "created_at": created,
            "app": "321Backup", "format": MARKER_FORMAT}
    d = _safe_dirs(mount_path, (MARKER_DIR,), create=True)
    path = _marker_path(mount_path)
    tmp = path + ".tmp"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    _fsync_dir(d)


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# ── Small helpers ────────────────────────────────────────────────────────

def _int_setting(app, key: str, default: int) -> int:
    try:
        return int(app.config.get(key, default))
    except (TypeError, ValueError):
        return default


def _app_ctx(app):
    from flask import has_app_context
    return nullcontext() if has_app_context() else app.app_context()


def _probe_key(dev: DeviceInfo) -> str:
    return f"uuid:{dev.fs_uuid}" if dev.fs_uuid else f"dev:{dev.key}"


def _device_for_drive(devices: list[DeviceInfo], drive) -> DeviceInfo | None:
    if drive.fs_uuid:
        for d in devices:
            if d.fs_uuid == drive.fs_uuid:
                return d
        return None
    for d in devices:   # no fs_uuid recorded (should not happen): fall back to the last device path
        if d.is_321 and drive.device_path and d.dev_path == drive.device_path:
            return d
    return None


def _unique_name(base: str) -> str:
    from app.models import Drive
    base = base if DRIVE_NAME_RE.match(base or "") else "Drive"
    if not Drive.query.filter_by(name=base).first():
        return base
    for i in range(2, 1000):
        suffix = f"-{i}"
        cand = base[: 12 - len(suffix)] + suffix
        if not Drive.query.filter_by(name=cand).first():
            return cand
    return uuidlib.uuid4().hex[:12]


def _is_mounted_by_us(drive_id: int | None) -> bool:
    with _lock:
        return drive_id is not None and drive_id in _mounted


def _space_from(backend, drive, mount_path: str) -> None:
    total, free = backend.statvfs(mount_path)
    drive.capacity_bytes = total
    drive.free_bytes = free
    drive.used_bytes = max(0, total - free)


def update_space(app, drive, mount_path: str) -> None:
    """Refresh drive.capacity/used/free from the mounted fs (caller commits)."""
    _space_from(get_backend(app), drive, mount_path)


# ── Mounting for jobs ────────────────────────────────────────────────────

@contextmanager
def mounted(app, drive, *, holder: str = "job", cancel_cb=None,
            wait_seconds: float = MOUNT_WAIT_SECONDS) -> Iterator[str]:
    """Mount `drive`, yield its mount path, always unmount afterwards.

    ``holder`` is "job" (job thread) or "request" (explorer request thread).
    Holders of the same kind share one mount (re-entrant, refcounted). A request
    never joins a job's mount (DriveError); a job waits up to ``wait_seconds`` for
    request holders to release the drive (calling ``cancel_cb`` while it waits),
    then raises DriveError. The marker is checked so a different SSD can never be
    mistaken for `drive`; if the drive was renamed in the UI the marker is
    rewritten. Unmount errors are logged and swallowed so they never mask the
    original exception.
    """
    if holder not in HOLDERS:
        raise ValueError(f"invalid mount holder {holder!r}")
    backend = get_backend(app)
    drive_id = drive.id
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    logged_wait = False
    while True:
        with _lock:
            rec = _mounted.get(drive_id)
            if rec is None:
                path = _mount_new(backend, drive, holder)
                break
            if holder == "request" and rec.holders.get("job"):
                raise DriveError(f"drive {drive.name} is in use by a job")
            if holder == "job" and rec.holders.get("request"):
                if time.monotonic() >= deadline:
                    raise DriveError(f"drive {drive.name} is still being read by the backup explorer; "
                                     f"gave up waiting after {int(wait_seconds)} s")
            else:
                rec.refcount += 1
                rec.holders[holder] = rec.holders.get(holder, 0) + 1
                path = rec.path
                break
        if not logged_wait:
            logged_wait = True
            logger.info("waiting for the explorer to release drive %s", drive.name)
        if cancel_cb is not None:
            cancel_cb()
        time.sleep(MOUNT_WAIT_POLL)
    try:
        yield path
    finally:
        _release(backend, drive_id, drive.name, holder)


def _mount_new(backend, drive, holder: str) -> str:
    """Mount a drive nobody holds and register it. Caller holds _lock."""
    dev = _device_for_drive(backend.list_devices(), drive)
    if dev is None:
        raise DriveError(f"drive {drive.name} is not in the dock")
    if dev.key in _claimed:
        raise DriveError(f"drive {drive.name} is being initialized")
    path = backend.mount(dev)
    try:
        marker = read_marker(path)
        if marker is None:
            raise DriveError(f"drive {drive.name}: marker {MARKER_DIR}/{MARKER_FILE} missing or unreadable")
        if marker.get("uuid") != drive.uuid:
            raise DriveError(f"device {dev.dev_path} carries drive {marker.get('name')!r} "
                             f"({marker.get('uuid')}), not {drive.name}")
        if marker.get("name") != drive.name:
            write_marker(path, drive)
    except BaseException:
        try:
            backend.unmount(dev)
        except Exception:
            logger.exception("unmount after failed marker check of %s failed", drive.name)
        raise
    _mounted[drive.id] = _MountRec(drive_id=drive.id, path=path, dev=dev, holders={holder: 1})
    return path


def _release(backend, drive_id: int, name: str, holder: str = "job") -> None:
    with _lock:
        rec = _mounted.get(drive_id)
        if rec is None:          # forgotten because the device vanished
            return
        rec.refcount -= 1
        if rec.holders.get(holder, 0) > 0:
            rec.holders[holder] -= 1
        if rec.refcount > 0:
            return
        del _mounted[drive_id]
        try:
            backend.unmount(rec.dev)
        except Exception as exc:
            logger.error("unmount of drive %s failed: %s", name, exc)
            try:
                from app.services.events import event
                event("ERROR", "DRIVE_UNMOUNT_FAILED", str(exc), drive=name)
            except Exception:
                pass


def remount(app, drive) -> str:
    """Inside `mounted()`: unmount and mount again (drops the page cache so the
    following reads come from the SSD). Returns the (possibly new) mount path.

    Raises DriveError when the cycle cannot really happen (another holder, umount
    refused as busy, device gone, mount failed): callers must then treat what they
    meant to verify as unverified, never fall back to reading through the old mount."""
    backend = get_backend(app)
    with _lock:
        rec = _mounted.get(drive.id)
        if rec is None:
            raise DriveError(f"drive {drive.name} is not mounted by this job")
        if rec.holders.get("request"):
            raise DriveError(f"drive {drive.name} is being read by the backup explorer; cannot remount it")
        backend.unmount(rec.dev)
        dev = _device_for_drive(backend.list_devices(), drive)
        if dev is None:
            del _mounted[drive.id]
            raise DriveError(f"drive {drive.name} disappeared during remount")
        try:
            rec.path = backend.mount(dev)
        except BaseException:
            del _mounted[drive.id]      # nothing is mounted any more: nothing to release
            raise
        rec.dev = dev
        marker = read_marker(rec.path)
        if marker is None or marker.get("uuid") != drive.uuid:
            raise DriveError(f"drive {drive.name}: marker mismatch after remount")
        return rec.path


def is_mounted(drive) -> bool:
    """True while a job or an explorer request holds the drive mounted (in-process registry)."""
    return _is_mounted_by_us(getattr(drive, "id", None))


def held_by_request(drive) -> bool:
    """True while the backup explorer (a web request) holds the drive mounted."""
    with _lock:
        rec = _mounted.get(getattr(drive, "id", None))
        return rec is not None and rec.holders.get("request", 0) > 0


def forget_unmounted_stale(app=None, present_keys: set[str] | None = None) -> list[int]:
    """Drop registry entries whose device is gone from the dock (lazily unmounting
    the dead mount point). Returns the drive ids forgotten."""
    from flask import current_app
    app = app or current_app._get_current_object()
    backend = get_backend(app)
    if present_keys is None:
        try:
            present_keys = {d.key for d in backend.list_devices()}
        except DriveError as exc:
            logger.warning("forget_unmounted_stale: cannot list devices: %s", exc)
            return []
    gone: list[int] = []
    with _lock:
        for drive_id, rec in list(_mounted.items()):
            if rec.dev.key in present_keys:
                continue
            del _mounted[drive_id]
            gone.append(drive_id)
            try:
                backend.unmount_path(rec.path)
            except Exception as exc:
                logger.warning("cleanup of vanished mount %s failed: %s", rec.path, exc)
    return gone


# ── Eject / safety ───────────────────────────────────────────────────────

def safe_to_remove(drive) -> bool:
    """Present, not mounted, and not referenced by a queued/running job."""
    from app.services import jobs
    if not drive.present or _is_mounted_by_us(drive.id):
        return False
    if drive.id in jobs.busy_drive_ids():
        return False
    for d in _devices:
        if d.get("drive_id") == drive.id and d.get("mounted"):
            return False
    return True


def eject(app, drive) -> tuple[bool, str]:
    """Make sure `drive` is unmounted so it can be pulled. Refuses while a job uses it."""
    from app.services import jobs
    from app.services.events import event

    if drive.id in jobs.busy_drive_ids() or _is_mounted_by_us(drive.id):
        return False, f"{drive.name} is in use by a job; cancel it or wait for it to finish"
    backend = get_backend(app)
    with _lock:
        if _is_mounted_by_us(drive.id):
            return False, f"{drive.name} is in use by a job"
        try:
            dev = _device_for_drive(backend.list_devices(), drive)
        except DriveError as exc:
            return False, str(exc)
        if dev is None:
            return False, f"{drive.name} is not in the dock"
        if dev.key in _claimed:
            return False, f"{drive.name} is being initialized"
        if dev.mountpoint:
            try:
                backend.unmount(dev)
            except DriveError as exc:
                return False, f"unmount failed: {exc}"
        for d in _devices:
            if d.get("drive_id") == drive.id:
                d["mounted"] = False
                d["safe_to_remove"] = True
    event("INFO", "DRIVE_EJECTED", f"{drive.name} is safe to remove", drive=drive.name)
    return True, f"{drive.name} is safe to remove"


# ── Polling ──────────────────────────────────────────────────────────────

def current_devices() -> list[dict]:
    """Snapshot of the dock from the last poll (JSON-able), with live mount state."""
    with _lock:
        out = [dict(d) for d in _devices]
        mounted_ids = set(_mounted)
        claimed = set(_claimed)
    for d in out:
        if d.get("drive_id") in mounted_ids or d["key"] in claimed:
            d["mounted"] = d["mounted"] or d.get("drive_id") in mounted_ids
            d["busy"] = True
            d["safe_to_remove"] = False
    return out


def _probe(backend, dev: DeviceInfo) -> tuple[dict | None, str, int | None, int | None]:
    """Mount briefly, read the marker and space, unmount. Caller holds _lock."""
    path = backend.mount(dev)
    try:
        marker = read_marker(path)
        try:
            total, free = backend.statvfs(path)
        except DriveError:
            total = free = None
        return marker, ("" if marker else _NO_MARKER), total, free
    finally:
        try:
            backend.unmount(dev)
        except Exception as exc:
            logger.error("unmount after probing %s failed: %s", dev.dev_path, exc)


def _adopt(backend, dev: DeviceInfo, drives: list, live_fs_uuids: set):
    """Identify a 321-labelled device whose fs_uuid matches no Drive. Returns the
    Drive (existing or newly created) or None (unrecognized). Caller holds _lock."""
    from app import db
    from app.models import Drive
    from app.services.events import event

    pkey = _probe_key(dev)
    cached = _probe_cache.get(pkey)
    now = time.monotonic()
    if cached is not None:
        drive_uuid, ts, detail = cached
        if drive_uuid:
            drive = next((d for d in drives if d.uuid == drive_uuid), None)
            if drive is not None:
                return drive
        elif detail == _NO_MARKER or now - ts < PROBE_RETRY_SECONDS:
            return None
    try:
        marker, detail, total, free = _probe(backend, dev)
    except DriveError as exc:
        _probe_cache[pkey] = (None, now, f"mount failed: {exc}")
        logger.warning("cannot probe %s: %s", dev.dev_path, exc)
        return None
    if marker is None:
        _probe_cache[pkey] = (None, now, detail)
        event("WARNING", "DRIVE_UNRECOGNIZED",
              f"{dev.dev_path} is labelled {dev.fs_label} but has no 321Backup marker",
              dev=dev.dev_path, serial=dev.serial)
        return None

    drive = next((d for d in drives if d.uuid == marker["uuid"]), None)
    if drive is not None and drive.fs_uuid and drive.fs_uuid in live_fs_uuids:
        # A byte-for-byte clone of a drive that is also in the dock: never let two
        # devices fight over one Drive record.
        _probe_cache[pkey] = (None, now, _NO_MARKER)
        event("WARNING", "DRIVE_DUPLICATE",
              f"{dev.dev_path} carries the marker of {drive.name}, which is already in the dock; ignored",
              dev=dev.dev_path, drive=drive.name)
        return None
    if drive is not None:
        old = drive.fs_uuid
        drive.fs_uuid = dev.fs_uuid
        event("INFO", "DRIVE_FS_CHANGED", f"{drive.name}: filesystem UUID {old} → {dev.fs_uuid}",
              drive=drive.name)
    else:
        name = _unique_name(str(marker.get("name") or "")[:12])
        drive = Drive(uuid=marker["uuid"], name=name, fs_uuid=dev.fs_uuid, serial=dev.serial,
                      model=dev.model, capacity_bytes=total, free_bytes=free,
                      used_bytes=(total - free) if total is not None and free is not None else None,
                      present=False, first_seen=datetime.utcnow(),
                      notes="Adopted from an existing 321Backup marker.")
        db.session.add(drive)
        db.session.flush()
        drives.append(drive)
        msg = f"adopted drive {name} from its marker"
        if name != marker.get("name"):
            msg += f" (marker name {marker.get('name')!r} was taken)"
        event("INFO", "DRIVE_ADOPTED", msg, drive=name, serial=dev.serial)
    if total is not None and free is not None:
        drive.capacity_bytes, drive.free_bytes, drive.used_bytes = total, free, max(0, total - free)
    _probe_cache[pkey] = (drive.uuid, now, "")
    return drive


def _classify(dev: DeviceInfo, drive) -> str:
    if dev.is_321:
        return "drive" if drive is not None else "unrecognized"
    if dev.has_fs or dev.partitions:
        return "foreign"
    return "blank"


def _job_log_for_drive(drive_id: int, message: str) -> None:
    """Append a WARNING line to the running job if it is working on drive_id."""
    from app import db
    from app.models import Job, JobLog
    from app.services import jobs

    jid = jobs.current_job_id()
    if jid is None:
        return
    job = db.session.get(Job, jid)
    if job is not None and job.drive_id == drive_id:
        db.session.add(JobLog(job_id=jid, level="WARNING", message=message))


def poll(app) -> None:
    """Refresh drive presence from the dock. Safe to call every few seconds."""
    if not _poll_lock.acquire(blocking=False):
        return
    try:
        with _app_ctx(app):
            _poll(app)
    except Exception:
        logger.exception("drive poll failed")
        try:
            from app import db
            db.session.rollback()
        except Exception:
            pass
    finally:
        _poll_lock.release()


def _poll(app) -> None:
    global _devices
    from app import db
    from app.models import Drive
    from app.services import jobs
    from app.services.events import event

    backend = get_backend(app)
    try:
        devices = backend.list_devices()
    except DriveError as exc:
        logger.warning("drive poll: %s", exc)
        return

    busy_ids = jobs.busy_drive_ids()
    drives = Drive.query.all()
    by_fs = {d.fs_uuid: d for d in drives if d.fs_uuid}
    now = datetime.utcnow()
    seen_ids: set[int] = set()
    inserted: list = []
    snapshot: list[dict] = []
    present_keys = {d.key for d in devices}
    live_probe_keys = {_probe_key(d) for d in devices}
    live_fs_uuids = {d.fs_uuid for d in devices if d.fs_uuid}

    with _lock:
        for k in list(_probe_cache):
            if k not in live_probe_keys:
                del _probe_cache[k]
        claimed = set(_claimed)
        mounted_ids = set(_mounted)

        for dev in devices:
            drive = None
            if dev.key not in claimed and dev.is_321:
                drive = by_fs.get(dev.fs_uuid) if dev.fs_uuid else None
                if drive is None:
                    drive = _adopt(backend, dev, drives, live_fs_uuids)
                    if drive is not None and drive.fs_uuid:
                        by_fs[drive.fs_uuid] = drive
                    if drive is not None and dev.mountpoint:
                        dev.mountpoint = None    # the probe left it unmounted
            busy = dev.key in claimed
            if drive is not None:
                seen_ids.add(drive.id)
                busy = busy or drive.id in busy_ids or drive.id in mounted_ids
                if not drive.present:
                    inserted.append(drive)
                drive.present = True
                if drive.last_seen is None or now - drive.last_seen >= LAST_SEEN_RESOLUTION:
                    drive.last_seen = now
                if drive.device_path != dev.dev_path:
                    drive.device_path = dev.dev_path
                if drive.bay != dev.bay:
                    drive.bay = dev.bay
                if dev.serial and drive.serial != dev.serial:
                    drive.serial = dev.serial
                if dev.model and drive.model != dev.model:
                    drive.model = dev.model
                # Left mounted by a crash or by hand: unmount so it is safe to pull.
                if dev.mountpoint and not busy and jobs.current_job_id() is None:
                    try:
                        backend.unmount(dev)
                        dev.mountpoint = None
                        logger.info("unmounted stale mount of %s", drive.name)
                    except DriveError as exc:
                        logger.warning("cannot unmount stale mount of %s: %s", drive.name, exc)
            mounted_now = bool(dev.mountpoint) or (drive is not None and drive.id in mounted_ids)
            snapshot.append({
                "key": dev.key,
                "dev_path": dev.dev_path,
                "serial": dev.serial,
                "model": dev.model,
                "size_bytes": dev.size_bytes,
                "fs_type": dev.fs_type,
                "fs_label": dev.fs_label,
                "fs_uuid": dev.fs_uuid,
                "bay": dev.bay,
                "kind": _classify(dev, drive),
                "drive_id": drive.id if drive is not None else None,
                "drive_name": drive.name if drive is not None else None,
                "mounted": mounted_now,
                "busy": busy,
                "safe_to_remove": not mounted_now and not busy,
            })
        _devices = snapshot

    removed = []
    for drive in drives:
        if drive.present and drive.id not in seen_ids:
            drive.present = False
            drive.device_path = None
            removed.append(drive)
            if drive.id in busy_ids:
                _job_log_for_drive(drive.id, f"drive {drive.name} was removed from the dock while in use")
    db.session.commit()

    if removed:
        forget_unmounted_stale(app, present_keys)
    for drive in removed:
        in_use = drive.id in busy_ids
        event("WARNING" if in_use else "INFO", "DRIVE_REMOVED",
              f"{drive.name} removed" + (" while a job was using it" if in_use else ""),
              drive=drive.name)
    for drive in inserted:
        event("INFO", "DRIVE_INSERTED", f"{drive.name} inserted", drive=drive.name, bay=drive.bay)
        if app.config.get("SYNC_ON_INSERT", True):
            _schedule_insert_sync(app, drive.id)


# ── Sync on insert ───────────────────────────────────────────────────────

def _schedule_insert_sync(app, drive_id: int) -> None:
    settle = max(0, _int_setting(app, "INSERT_SETTLE_SECONDS", 30))
    if settle == 0:
        _insert_sync(app, drive_id)
        return
    run_at = datetime.now(timezone.utc) + timedelta(seconds=settle)
    try:
        from app.services import scheduler
        schedule_once = getattr(scheduler, "schedule_once", None)
        if schedule_once is not None:
            schedule_once(app, run_at, _insert_sync, [app, drive_id])
            return
    except Exception:
        logger.warning("scheduler.schedule_once unavailable; using a timer for drive %s", drive_id,
                       exc_info=True)
    t = threading.Timer(settle, _insert_sync, args=(app, drive_id))
    t.daemon = True
    t.name = f"321backup-insert-sync-{drive_id}"
    t.start()


def _insert_sync(app, drive_id: int) -> None:
    """Deferred part of sync-on-insert: re-check presence, then queue the sync."""
    from flask import has_app_context
    pushed = not has_app_context()
    ctx = app.app_context() if pushed else nullcontext()
    try:
        with ctx:
            from app import db
            from app.models import Drive
            from app.services import jobs
            try:
                db.session.expire_all()
                drive = db.session.get(Drive, drive_id)
                if drive is None or not drive.present:
                    logger.info("insert sync for drive %s skipped: no longer present", drive_id)
                    return
                if not app.config.get("SYNC_ON_INSERT", True):
                    return
                jobs.submit("sync", "sync.run_sync", drive_id=drive_id,
                            params={"drive_id": drive_id}, trigger="insert")
            except Exception:
                db.session.rollback()
                logger.exception("could not queue insert sync for drive %s", drive_id)
            finally:
                if pushed:
                    db.session.remove()
    except Exception:
        logger.exception("insert sync for drive %s failed", drive_id)


# ── Initialize (job handler) ─────────────────────────────────────────────

def _wait_for_321(backend, key: str, label: str, ctx, attempts: int = 20) -> DeviceInfo:
    last = None
    for i in range(attempts):
        last = backend.find(key)
        if last is not None and last.fs_label == label and last.fs_uuid:
            return last
        time.sleep(0.5 if i < 4 else 1.0)
    state = "gone" if last is None else f"label={last.fs_label!r} uuid={last.fs_uuid!r}"
    raise DriveError(f"device {key} did not come back as {label} after formatting ({state})")


EXPECT_FIELDS = ("serial", "size_bytes", "fs_uuid", "model", "kind")


def device_identity(dev: DeviceInfo, kind: str) -> dict:
    """What the operator confirmed about a device (stored in the initialize job)."""
    return {"serial": dev.serial or "", "size_bytes": int(dev.size_bytes or 0),
            "fs_uuid": dev.fs_uuid or "", "model": dev.model or "", "kind": kind}


def _identity_mismatch(expect: dict, now: dict) -> list[str]:
    out = []
    for k in EXPECT_FIELDS:
        if k not in expect:
            continue
        a, b = expect.get(k), now.get(k)
        if k == "size_bytes":
            a, b = int(a or 0), int(b or 0)
        else:
            a, b = str(a or ""), str(b or "")
        if a != b:
            out.append(f"{k} was {a or '-'}, is now {b or '-'}")
    return out


def run_initialize(ctx, device_key: str, name: str, notes: str = "", force: bool = False,
                   expect: dict | None = None) -> str:
    """Job handler: wipe and format a dock device as a new 321Backup drive.

    ``expect`` is the device as the operator saw and confirmed it (serial, size,
    filesystem UUID, model, kind — see device_identity). The job may run long after
    it was queued (behind a sync) and a device key can be a bare /dev path, so the
    device is re-identified at run time and the job refuses if anything differs:
    a swapped SSD or a renamed /dev node is never wiped by mistake."""
    from app import db
    from app.models import Drive, Job
    from app.services.events import event

    app = ctx.app
    name = (name or "").strip()
    if not DRIVE_NAME_RE.match(name):
        raise ValueError(f"invalid drive name {name!r} (1-12 of A-Z a-z 0-9 _ -)")
    if Drive.query.filter_by(name=name).first():
        raise ValueError(f"a drive named {name!r} already exists")
    backend = get_backend(app)

    with _lock:
        dev = backend.find(device_key)
        if dev is None:
            raise DriveError(f"device {device_key} is not in the dock")
        if device_key in _claimed:
            raise DriveError(f"device {device_key} is already being initialized")
        old = Drive.query.filter_by(fs_uuid=dev.fs_uuid).first() if dev.fs_uuid else None
        if expect is not None:
            kind_now = "drive" if (dev.is_321 and old is not None) else _classify(dev, None)
            diff = _identity_mismatch(expect, device_identity(dev, kind_now))
            if diff:
                raise DriveError(f"device {device_key} ({dev.dev_path}) is not the device that was confirmed: "
                                 + "; ".join(diff) + ". Nothing was erased; check the dock and try again.")
        if dev.is_321 and not force:
            who = f"drive {old.name}" if old else f"label {dev.fs_label}"
            raise DriveError(f"{dev.dev_path} already holds a 321Backup filesystem ({who}); "
                             "re-initializing would erase its backups (force required)")
        if old is not None and (old.id in _mounted or old.id in _busy_other(ctx.job_id)):
            raise DriveError(f"drive {old.name} is in use by another job")
        _claimed.add(device_key)
    try:
        ctx.info(f"initializing {dev.dev_path} (serial {dev.serial or '-'}, {dev.model or 'unknown model'}, "
                 f"{dev.size_bytes} bytes) as {name}; previous contents: "
                 f"{dev.fs_type or 'none'} {dev.fs_label or ''}".rstrip())
        event("WARNING", "DRIVE_INITIALIZING", f"formatting {dev.dev_path} as {name}",
              dev=dev.dev_path, serial=dev.serial, job=ctx.job_id)
        ctx.check_cancel()
        if dev.mountpoint:
            ctx.info(f"unmounting {dev.mountpoint}")
            backend.unmount(dev)
        ctx.progress(5)
        backend.initialize(dev, name)
        ctx.progress(60)
        ctx.info("filesystem created")

        new = _wait_for_321(backend, device_key, fs_label_for(name), ctx)
        drive = Drive(uuid=str(uuidlib.uuid4()), name=name, fs_uuid=new.fs_uuid, serial=new.serial,
                      model=new.model, first_seen=datetime.utcnow(), last_seen=datetime.utcnow(),
                      present=True, device_path=new.dev_path, bay=new.bay, notes=notes or "")
        path = backend.mount(new)
        try:
            write_marker(path, drive)
            nights_dir(path, create=True)
            _fsync_dir(drive_root(path))
            _space_from(backend, drive, path)
        finally:
            backend.unmount(new)
        ctx.progress(90)

        if old is not None:
            old.fs_uuid = None
            for n in old.nights:
                n.status = "missing"
                n.detail = f"drive re-initialized as {name} on {datetime.utcnow():%Y-%m-%d}"
            ctx.warn(f"previous drive {old.name} was erased; its record is kept (forget it in the UI)")
        db.session.add(drive)
        db.session.flush()
        job = db.session.get(Job, ctx.job_id)
        if job is not None:
            job.drive_id = drive.id
        db.session.commit()
        with _lock:
            _probe_cache[_probe_key(new)] = (drive.uuid, time.monotonic(), "")
        event("INFO", "DRIVE_INITIALIZED", f"{dev.dev_path} initialized as {name}",
              drive=name, serial=new.serial, fs_uuid=new.fs_uuid)
        gib = (drive.capacity_bytes or 0) / 1024 ** 3
        return f"initialized {name} ({gib:.1f} GiB)"
    finally:
        with _lock:
            _claimed.discard(device_key)


def _busy_other(job_id: int) -> set[int]:
    from app.models import Job
    return {j.drive_id for j in Job.query.filter(Job.status.in_(("queued", "running")),
                                                 Job.drive_id.isnot(None), Job.id != job_id).all()}
