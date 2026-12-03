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
    {"uuid", "name", "created_at", "app": "321Backup", "format": 2,
     "install_id", "fs_uuid"}
and its data under <mount>/321backup/nights/<YYYY-MM-DD>/. Format 1 markers (no
install_id / fs_uuid) are still read; they are upgraded on the next mount.

Identity (what may be used automatically). A device is only ever mounted,
synced, scrubbed or pruned automatically when it is a registered Drive: its
filesystem UUID is the one recorded for that Drive (and its serial, when both
sides have one) AND the marker on it carries that Drive's uuid. The marker is
read without mounting (backend.probe_marker) before the first read-write mount.
Everything else is only listed, with one of these kinds:

    drive         registered and matching: used normally
    blank         no filesystem, no partitions (Initialize needs the name typed twice)
    foreign       other data (Initialize also needs the serial typed)
    unrecognized  321B-* label but no readable marker
    adoptable     a valid marker this installation never registered (another
                  321Backup install, or a lost database): Adopt needs the name typed
    conflict      the marker names a registered Drive but the filesystem UUID or
                  serial differ (a copied marker, or the drive restored onto a new
                  SSD): the operator must confirm it on the dashboard
    duplicate     two devices with the same filesystem UUID (a dd clone): neither is used
    outside_dock  not on the pinned dock (DRIVE_ALLOWED_MODELS / DRIVE_ALLOWED_PATHS)

The one automatic registration is the lost-database case: a marker written by THIS
installation (install_id) for exactly this filesystem (fs_uuid) is re-registered,
with a WARNING event.

Unclean removal and repair. A Drive's ``dirty_since`` is set when it is mounted
and cleared by a clean unmount. A drive that leaves the dock while it is mounted,
busy or dirty gets ``unsafe_removal_at`` (ERROR event, dashboard banner, Kuma
DOWN). When it comes back, a repair job runs before the insert sync: e2fsck -p
first (any mount of a dirty drive runs it), then unfinished copies are removed and
the nights the interrupted job was touching (``repair_nights``) are re-verified;
corrupt ones are re-copied by the sync if headset still has them.

The in-process registry `_mounted` (drive_id → mount record) together with
jobs.busy_drive_ids() is what keeps poll() and the job thread from stepping on
each other. Every mount/unmount DECISION is taken while holding `_lock`, but the slow
work (e2fsck, probe, mount, umount) runs without it: the drive's record stays in
`_mounted` (``ready=False``) meanwhile, so nobody else uses it, and page renders,
health() and the dock poll never wait minutes for a USB disk (OPS-4).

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
from app.services.drives.base import FSCK_OK_MAX, DeviceInfo, DriveBusyError, DriveError, fs_label_for

logger = logging.getLogger(__name__)

MARKER_DIR = ".321backup"
MARKER_FILE = "drive.json"
DATA_DIR = "321backup"
NIGHTS_DIR = "nights"
MARKER_FORMAT = 2
MARKER_FORMATS = (1, 2)
PROBE_RETRY_SECONDS = 300      # retry a probe whose mount failed at most this often
LAST_SEEN_RESOLUTION = timedelta(seconds=60)   # avoid a DB write on every poll
MOUNT_WAIT_SECONDS = 900       # how long a job waits for the explorer to release a drive
MOUNT_WAIT_POLL = 1.0
HOLDERS = ("job", "request")
_NO_MARKER = "no readable marker"


@dataclass
class _MountRec:
    drive_id: int
    path: str | None
    dev: DeviceInfo | None
    refcount: int = 1
    holders: dict = field(default_factory=dict)    # "job"|"request" → count
    # False while the first mount (fsck, probe, mount, marker check) or a remount is in
    # progress. That work runs WITHOUT _lock held (it can take minutes: e2fsck, a slow
    # USB disk); the record in _mounted is what tells everyone else the drive is busy.
    ready: bool = True
    reseat_reported: bool = False      # the poll saw this mount's disk come back under a new name


_lock = threading.RLock()                 # guards every mount/unmount decision + the state below
_poll_lock = threading.Lock()             # overlapping polls just skip
_mounted: dict[int, _MountRec] = {}       # drive_id → mount held by a job
_claimed: set[str] = set()                # device keys being initialized
# drive_id → the dead device name of a mount released after its disk vanished (pulled while
# mounted). If the poll then finds the drive under another name without ever having seen it
# absent, it was pulled and put back between two polls: an unsafe removal.
_released_dead: dict[int, str] = {}
_crypt_busy: set[int] = set()             # drive ids whose keys / encryption are being changed
_probe_cache: dict[str, tuple[dict | None, float, str]] = {}   # probe key → (marker|None, ts, detail)
_devices: list[dict] = []                 # last poll's snapshot for the UI
_ambiguous_fs: set[str] = set()           # fs UUIDs seen on more than one device (clones)
_reported: set[str] = set()               # identity warnings already emitted (no repeat every poll)
_startup_scan = False                     # next poll treats docked drives as just inserted
# Start-up recovery (unmounting what a crash left mounted) is running on the job thread:
# the dock poll waits, so it neither races the cleanup nor swallows its warning events.
_startup_recovering = False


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
    return _valid_marker(data)


def _valid_marker(data) -> dict | None:
    if not isinstance(data, dict):
        return None
    u = data.get("uuid")
    if not isinstance(u, str):
        return None
    try:
        uuidlib.UUID(u)
    except ValueError:
        return None
    if data.get("format", 1) not in MARKER_FORMATS:
        return None
    return data


def _marker_data(drive, created: str) -> dict:
    return {"uuid": drive.uuid, "name": drive.name, "created_at": created,
            "app": "321Backup", "format": MARKER_FORMAT,
            "install_id": install_id(), "fs_uuid": drive.fs_uuid or ""}


def marker_outdated(marker: dict, drive) -> bool:
    """The marker on the drive should be rewritten (renamed drive, old format, ...)."""
    return (marker.get("name") != drive.name or marker.get("format") != MARKER_FORMAT
            or marker.get("install_id") != install_id() or (marker.get("fs_uuid") or "") != (drive.fs_uuid or ""))


def write_marker(mount_path: str, drive) -> None:
    """Write/refresh the marker for `drive` atomically (keeps the original created_at)."""
    old = read_marker(mount_path) or {}
    created = old.get("created_at") if old.get("uuid") == drive.uuid else None
    if not created:
        created = (drive.first_seen or datetime.utcnow()).replace(microsecond=0).isoformat() + "Z"
    data = _marker_data(drive, created)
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


# ── Installation id ──────────────────────────────────────────────────────

_install_id: str | None = None
_INSTALL_ID_RE = __import__("re").compile(r"^[A-Za-z0-9-]{8,64}$")


def install_id(app=None) -> str:
    """Id of this 321Backup installation, written into every marker. Read from the
    root-owned INSTALL_ID_FILE (install.sh writes it, so it survives losing the app
    database); without that file (development, tests) one is kept in the app DB."""
    global _install_id
    if _install_id:
        return _install_id
    from flask import current_app
    app = app or current_app._get_current_object()
    val = str(app.config.get("INSTALL_ID") or "")
    if not _INSTALL_ID_RE.match(val):
        try:
            with open(app.config.get("INSTALL_ID_FILE") or "/etc/321backup/install-id", encoding="utf-8") as fh:
                val = fh.read(128).strip()
        except OSError:
            val = ""
    if not _INSTALL_ID_RE.match(val):
        from app.models import get_state, set_state
        val = get_state("install_id") or ""
        if not _INSTALL_ID_RE.match(val):
            val = str(uuidlib.uuid4())
            set_state("install_id", val)
    _install_id = val
    return val


# ── Dock pin ─────────────────────────────────────────────────────────────

def _patterns(value) -> list[str]:
    return [p.strip() for p in str(value or "").split(",") if p.strip()]


def pin_problem(dev: DeviceInfo, app=None) -> str | None:
    """Why ``dev`` is not on the pinned dock, or None. The pin (DRIVE_ALLOWED_MODELS /
    DRIVE_ALLOWED_PATHS, from helper.conf or .env) is empty by default = any USB disk.
    The privileged helper enforces the same pin itself (plus DRIVE_ALLOWED_USB_IDS)."""
    import fnmatch
    from flask import current_app
    cfg = (app or current_app).config
    models = _patterns(cfg.get("DRIVE_ALLOWED_MODELS"))
    paths = _patterns(cfg.get("DRIVE_ALLOWED_PATHS"))
    if models:
        names = {(dev.model or "").strip().lower(), f"{dev.vendor or ''} {dev.model or ''}".strip().lower()}
        if not any(fnmatch.fnmatchcase(n, p.lower()) for n in names for p in models):
            return f"model '{(dev.vendor + ' ' + dev.model).strip() or '?'}' is not in DRIVE_ALLOWED_MODELS"
    if paths:
        if not dev.by_path or not any(fnmatch.fnmatchcase(dev.by_path, p) for p in paths):
            return f"port '{dev.by_path or '?'}' is not in DRIVE_ALLOWED_PATHS"
    return None


# ── Drive state written outside the job's session ────────────────────────

def _update_drive(drive_id: int, **cols) -> None:
    """UPDATE one Drive row on its own connection and commit at once. Used for state
    that must be on disk immediately (dirty flag, repair list) without committing
    whatever the calling job has pending in its session."""
    from app import db
    from app.models import Drive
    try:
        with db.engine.begin() as conn:
            conn.execute(Drive.__table__.update().where(Drive.__table__.c.id == drive_id).values(**cols))
    except Exception:
        logger.exception("could not update drive %s (%s)", drive_id, ", ".join(cols))


def _drive_cols(drive_id: int, *names: str) -> dict:
    from app import db
    from app.models import Drive
    t = Drive.__table__
    with db.engine.connect() as conn:
        row = conn.execute(t.select().with_only_columns(*[t.c[n] for n in names])
                           .where(t.c.id == drive_id)).first()
    return dict(zip(names, row)) if row is not None else {}


def mark_nights_touched(drive_id: int, nights, on: bool, intent: str = "write") -> None:
    """Add (on) or remove nights from the drive's repair list: the nights a job is
    writing (``intent="write"``) or deleting (``intent="delete"``) right now. Whatever
    is still listed when the drive comes back after a crash or an early pull is handled
    by the repair job: written nights are re-verified, deleted ones are deleted for good."""
    import json as _json
    from app.models import parse_repair_nights
    cur = _drive_cols(drive_id, "repair_nights").get("repair_nights")
    have = parse_repair_nights(cur)
    new = dict(have)
    for n in nights:
        key = n if isinstance(n, str) else n.isoformat()
        if on:
            new[key] = "delete" if intent == "delete" else "write"
        else:
            new.pop(key, None)
    if new != have or (cur and not cur.lstrip().startswith("{")):
        _update_drive(drive_id, repair_nights=_json.dumps(dict(sorted(new.items()))) if new else None)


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


def _norm_serial(s) -> str:
    return "".join(str(s or "").split()).lower()


def serial_conflict(dev: DeviceInfo, drive) -> bool:
    """Both sides know a serial and they differ."""
    return bool(drive.serial and dev.serial and _norm_serial(drive.serial) != _norm_serial(dev.serial))


def _device_for_drive(devices: list[DeviceInfo], drive) -> DeviceInfo | None:
    """The dock device holding ``drive``: same filesystem UUID (and the same serial when
    both are known), on the pinned dock. None if not docked. DriveError when the match
    is ambiguous (a clone) or the identity does not hold, so nothing is written to it."""
    if not drive.fs_uuid:
        return None          # never guess from a /dev path
    found = [d for d in devices if d.fs_uuid == drive.fs_uuid]
    if not found:
        return None
    if len(found) > 1:
        raise DriveError(f"{len(found)} devices carry the filesystem of {drive.name} "
                         f"({', '.join(d.dev_path for d in found)}): remove the copy; neither is used")
    dev = found[0]
    if serial_conflict(dev, drive):
        raise DriveError(f"{dev.dev_path} has the filesystem of {drive.name} but serial {dev.serial}, "
                         f"not {drive.serial}: confirm it on the dashboard before it is used")
    why = pin_problem(dev)
    if why:
        raise DriveError(f"{drive.name} ({dev.dev_path}) is not on the pinned dock: {why}")
    return dev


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
    # No _lock: a dict lookup is atomic, and this is called from every page render
    # (alerts → current_devices / safe_to_remove) while a mount may be in progress.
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
    # A blinking light (identify) never competes with real work on the drive.
    from app.services import identify
    identify.stop_for_drive(drive.id, f"{drive.name} is being mounted ({holder})")
    backend = get_backend(app)
    drive_id = drive.id
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    logged_wait = False
    while True:
        mount_it = False
        with _lock:
            rec = _mounted.get(drive_id)
            if rec is None:
                # Reserve the drive, then mount without holding _lock (fsck/mount can be slow).
                rec = _MountRec(drive_id=drive_id, path=None, dev=None, holders={holder: 1}, ready=False)
                _mounted[drive_id] = rec
                mount_it = True
            elif holder == "request" and (rec.holders.get("job") or not rec.ready):
                raise DriveError(f"drive {drive.name} is in use by a job" if rec.holders.get("job")
                                 else f"drive {drive.name} is being mounted or checked; try again shortly")
            elif holder == "job" and (rec.holders.get("request") or not rec.ready):
                if time.monotonic() >= deadline:
                    raise DriveError(f"drive {drive.name} is still being read by the backup explorer; "
                                     f"gave up waiting after {int(wait_seconds)} s")
            else:
                rec.refcount += 1
                rec.holders[holder] = rec.holders.get(holder, 0) + 1
                path = rec.path
                break
        if mount_it:
            try:
                path, dev = _mount_new(backend, drive)
            except BaseException:
                with _lock:
                    if _mounted.get(drive_id) is rec:
                        del _mounted[drive_id]
                raise
            with _lock:
                rec.path, rec.dev, rec.ready = path, dev, True
            break
        if not logged_wait:
            logged_wait = True
            logger.info("waiting for drive %s to be released", drive.name)
        if cancel_cb is not None:
            cancel_cb()
        time.sleep(MOUNT_WAIT_POLL)
    try:
        yield path
    finally:
        _release(backend, drive_id, drive.name, holder, rec)


def _still_listed(backend, dev: DeviceInfo) -> bool:
    try:
        # dev_path too: a disk pulled and reseated while mounted keeps serial and fs UUID
        # but gets a new kernel name (the dead one is still held by the mount), and the
        # lazy unmount of that dead mount is not a clean unmount.
        return any(d.key == dev.key and d.fs_uuid == dev.fs_uuid and d.dev_path == dev.dev_path
                   for d in backend.list_devices())
    except DriveError:
        return False


def mount_alive(app, drive_id: int) -> bool:
    """The mount held for ``drive_id`` still points at a listed device (same name): not
    a dead mount left by a disk pulled (and maybe put back under a new name)."""
    with _lock:
        rec = _mounted.get(drive_id)
        dev = rec.dev if rec is not None else None
    return dev is not None and _still_listed(get_backend(app), dev)


def _check_marker(marker: dict | None, drive, dev: DeviceInfo) -> None:
    if marker is None:
        raise DriveError(f"drive {drive.name}: marker {MARKER_DIR}/{MARKER_FILE} missing or unreadable")
    if marker.get("uuid") != drive.uuid:
        raise DriveError(f"device {dev.dev_path} carries drive {marker.get('name')!r} "
                         f"({marker.get('uuid')}), not {drive.name}")


def fsck_device(backend, drive, dev: DeviceInfo, why: str) -> tuple[int, str]:
    """Run e2fsck -p on the unmounted filesystem of ``drive`` and record the result.
    Raises DriveError when e2fsck left errors it could not fix (exit >= 4)."""
    from app.services.events import event
    if dev.mountpoint:
        backend.unmount(dev)
    logger.warning("checking the filesystem of %s (%s): %s", drive.name, dev.fs_device, why)
    code, out = backend.fsck(dev)
    now = datetime.utcnow()
    last = (out or "").strip().splitlines()[-1:] or [""]
    if code > FSCK_OK_MAX:
        msg = (f"e2fsck -p found errors on {drive.name} it could not fix safely (exit {code}): {last[0]}. "
               "The drive is not used until it is repaired; see 'Check & repair filesystem' on its page")
        _update_drive(drive.id, last_fsck_at=now, fsck_problem=msg[:2000])
        event("ERROR", "DRIVE_FSCK_FAILED", msg, drive=drive.name)
        raise DriveError(msg)
    _update_drive(drive.id, last_fsck_at=now, fsck_problem=None, dirty_since=None)
    if code:
        event("WARNING", "DRIVE_FSCK_REPAIRED",
              f"e2fsck -p repaired the filesystem of {drive.name} ({why}); its nights are re-checked",
              drive=drive.name)
    else:
        event("INFO", "DRIVE_FSCK_CLEAN", f"filesystem of {drive.name} is clean ({why})", drive=drive.name)
    return code, out


SMART_READ_WAIT_SECONDS = 160  # longer than one SMART read can take (linux.SMART_TIMEOUT + grace)


def _wait_for_smart_read(drive, timeout: float = SMART_READ_WAIT_SECONDS) -> None:
    """A SMART read of this drive that started just before its mount was reserved is let
    finish first: passthrough commands during the first I/O of a copy are what some USB
    bridges trip over. New reads are refused meanwhile (the drive counts as mounted)."""
    from app.services import health
    if not health.drive_being_read(drive.id):
        return
    logger.info("waiting for the SMART read of %s to finish before mounting it", drive.name)
    end = time.monotonic() + timeout
    while health.drive_being_read(drive.id):
        if time.monotonic() >= end:
            raise DriveError(f"drive {drive.name}: its SMART read did not finish within {int(timeout)} s")
        time.sleep(0.2)


def _mount_new(backend, drive) -> tuple[str, DeviceInfo]:
    """Mount a drive that mounted() has reserved in _mounted. Runs WITHOUT _lock held.
    Returns (mount path, device).

    Before the read-write mount: the device must be the registered one
    (_device_for_drive), its marker is read without mounting and must name this
    Drive, and a drive that was not cleanly unmounted last time (dirty) gets
    e2fsck -p first."""
    _wait_for_smart_read(drive)
    dev = _device_for_drive(backend.list_devices(), drive)
    if dev is None:
        raise DriveError(f"drive {drive.name} is not in the dock")
    if dev.key in _claimed:
        raise DriveError(f"drive {drive.name} is being initialized")
    if drive.id in _crypt_busy:
        raise DriveError(f"the keys or the encryption of {drive.name} are being changed; try again when that has finished")
    pending = _drive_cols(drive.id, "crypt_pending").get("crypt_pending")
    if pending and dev.encrypted:
        raise DriveError(f"{drive.name}: its {'new master key' if pending == 'rekey' else 'encryption'} has not "
                         "finished; it is resumed first (drive page)")
    state = _drive_cols(drive.id, "dirty_since", "fsck_problem")
    if state.get("dirty_since") is not None:
        fsck_device(backend, drive, dev, "it was not cleanly unmounted last time")
        dev = _device_for_drive(backend.list_devices(), drive) or dev
    elif state.get("fsck_problem"):
        raise DriveError(f"{drive.name}: {state['fsck_problem']}")
    if not dev.mountpoint:
        _check_marker(backend.probe_marker(dev), drive, dev)
    path = backend.mount(dev)
    _update_drive(drive.id, dirty_since=datetime.utcnow())
    try:
        marker = read_marker(path)
        _check_marker(marker, drive, dev)
        if marker_outdated(marker, drive):
            write_marker(path, drive)
    except BaseException:
        try:
            backend.unmount(dev)
            _update_drive(drive.id, dirty_since=None)
        except Exception:
            logger.exception("unmount after failed marker check of %s failed", drive.name)
        raise
    return path, dev


@contextmanager
def exclusive(app, drive) -> Iterator[DeviceInfo]:
    """Hold ``drive`` unmounted while its keys or encryption change (a job): nothing can
    mount it meanwhile. Yields its current device."""
    backend = get_backend(app)
    with _lock:
        if _is_mounted_by_us(drive.id):
            raise DriveError(f"{drive.name} is in use (mounted); try again when it is idle")
        if drive.id in _crypt_busy:
            raise DriveError(f"the keys or the encryption of {drive.name} are already being changed")
        dev = _device_for_drive(backend.list_devices(), drive)
        if dev is None:
            raise DriveError(f"{drive.name} is not in the dock")
        if dev.key in _claimed:
            raise DriveError(f"{drive.name} is being initialized")
        if dev.mountpoint:
            backend.unmount(dev)
            dev.mountpoint = None
        _crypt_busy.add(drive.id)
    try:
        yield dev
    finally:
        with _lock:
            _crypt_busy.discard(drive.id)


def device_of(app, drive) -> DeviceInfo | None:
    """The docked device of ``drive`` right now (None when it is not in the dock)."""
    return _device_for_drive(get_backend(app).list_devices(), drive)


def _release(backend, drive_id: int, name: str, holder: str = "job",
             rec: _MountRec | None = None) -> None:
    with _lock:
        cur = _mounted.get(drive_id)
        # Act only on the record this holder acquired. If it was forgotten (device
        # vanished) and the drive was docked and mounted again since, the registry
        # holds a NEW record owned by someone else: touching it would unmount the
        # drive under that holder and clear its dirty flag.
        if cur is None or (rec is not None and cur is not rec):
            return
        rec = cur
        rec.refcount -= 1
        if rec.holders.get(holder, 0) > 0:
            rec.holders[holder] -= 1
        if rec.refcount > 0:
            return
        if rec.dev is None:
            _mounted.pop(drive_id, None)
            return
        # Keep the record (not ready) while unmounting, so nobody mounts the drive again
        # half way; the unmount itself runs without _lock (umount of a busy or failing USB
        # disk can take minutes, and every page reads the dock state).
        rec.ready = False
    try:
        backend.unmount(rec.dev)
        if _still_listed(backend, rec.dev):
            _update_drive(drive_id, dirty_since=None)     # clean unmount
        else:
            # The device vanished (pulled while mounted); the lazy unmount of a dead
            # device is not clean, so the flag stays and the next mount checks it. The
            # poll compares the drive's next device name against this one.
            with _lock:
                _released_dead[drive_id] = rec.dev.dev_path
    except Exception as exc:
        logger.error("unmount of drive %s failed: %s", name, exc)
        try:
            from app.services.events import event
            event("ERROR", "DRIVE_UNMOUNT_FAILED", str(exc), drive=name)
        except Exception:
            pass
    finally:
        with _lock:
            if _mounted.get(drive_id) is rec:
                _mounted.pop(drive_id, None)


def remount(app, drive) -> str:
    """Inside `mounted()`: unmount and mount again (drops the page cache so the
    following reads come from the SSD). Returns the (possibly new) mount path.

    Raises DriveError when the cycle cannot really happen (another holder, umount
    refused as busy, device gone, mount failed): callers must then treat what they
    meant to verify as unverified, never fall back to reading through the old mount.
    The unmount and mount run without _lock held; the record is marked not ready
    meanwhile so nobody else joins the mount."""
    backend = get_backend(app)
    with _lock:
        rec = _mounted.get(drive.id)
        if rec is None or not rec.ready:
            raise DriveError(f"drive {drive.name} is not mounted by this job")
        if rec.holders.get("request"):
            raise DriveError(f"drive {drive.name} is being read by the backup explorer; cannot remount it")
        rec.ready = False
        old_dev = rec.dev

    def _forget() -> None:
        with _lock:
            if _mounted.get(drive.id) is rec:
                _mounted.pop(drive.id, None)       # nothing is mounted any more: nothing to release

    try:
        backend.unmount(old_dev)
    except BaseException:
        with _lock:
            rec.ready = True                       # still mounted as before
        raise
    try:
        dev = _device_for_drive(backend.list_devices(), drive)
    except BaseException:
        _forget()
        raise
    if dev is None:
        _forget()
        raise DriveError(f"drive {drive.name} disappeared during remount")
    try:
        path = backend.mount(dev)
    except BaseException:
        _forget()
        raise
    with _lock:
        rec.path, rec.dev, rec.ready = path, dev, True
    marker = read_marker(path)
    if marker is None or marker.get("uuid") != drive.uuid:
        raise DriveError(f"drive {drive.name}: marker mismatch after remount")
    return path


def is_mounted(drive) -> bool:
    """True while a job or an explorer request holds the drive mounted (in-process registry)."""
    return _is_mounted_by_us(getattr(drive, "id", None))


def held_by_request(drive) -> bool:
    """True while the backup explorer (a web request) holds the drive mounted."""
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
            if rec.dev is None or rec.dev.key in present_keys:
                continue            # still mounting (no device yet), or still in the dock
            _mounted.pop(drive_id, None)
            gone.append(drive_id)
            try:
                backend.unmount_path(rec.path)
            except Exception as exc:
                logger.warning("cleanup of vanished mount %s failed: %s", rec.path, exc)
    return gone


def startup_cleanup(app) -> list[str]:
    """At start-up nothing can be in use yet: unmount every dock drive a previous run left
    mounted (a crash or kill). Its dirty flag stays set, so the next mount runs
    e2fsck -p first. Returns the device paths unmounted."""
    from app.services.events import event
    backend = get_backend(app)
    try:
        devices = backend.list_devices()
    except DriveError as exc:
        logger.warning("start-up cleanup: cannot list devices: %s", exc)
        return []
    done = []
    with _lock:
        for dev in devices:
            if not (dev.is_321 and dev.mountpoint) or dev.key in _claimed:
                continue
            try:
                backend.unmount(dev)
                done.append(dev.dev_path)
                event("WARNING", "DRIVE_UNMOUNTED_AT_START",
                      f"{dev.dev_path} ({dev.fs_label}) was left mounted by the previous run; unmounted. It is "
                      "checked before its next use", dev=dev.dev_path)
            except DriveError as exc:
                event("ERROR", "DRIVE_UNMOUNT_FAILED",
                      f"{dev.dev_path} was left mounted by the previous run and cannot be unmounted: {exc}",
                      dev=dev.dev_path)
    return done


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

def _snapshot_keys(container) -> set:
    for _ in range(5):
        try:
            return set(container)
        except RuntimeError:        # changed size during the copy: try again
            continue
    return set()


def current_devices() -> list[dict]:
    """Snapshot of the dock from the last poll (JSON-able), with live mount state.

    Deliberately does not take _lock: every page render and health() call this, and
    _lock can be held by a dock poll that is probing a slow disk. _devices is replaced
    as a whole by each poll, so reading it without the lock is safe."""
    devices = _devices
    out = [dict(d) for d in devices]
    mounted_ids = _snapshot_keys(_mounted)
    claimed = _snapshot_keys(_claimed)
    for d in out:
        if d.get("drive_id") in mounted_ids or d["key"] in claimed:
            d["mounted"] = d["mounted"] or d.get("drive_id") in mounted_ids
            d["busy"] = True
            d["safe_to_remove"] = False
    return out


def _report_once(key: str, level: str, code: str, message: str, **fields) -> None:
    """Emit an identity warning once while the situation lasts (not on every poll)."""
    from app.services.events import event
    if key in _reported:
        return
    _reported.add(key)
    event(level, code, message, **fields)


_PROBE_BUSY = "busy: the helper is working on another drive"


def _probe(backend, dev: DeviceInfo) -> tuple[dict | None, str]:
    """Read the marker of an unknown 321-labelled device WITHOUT mounting it
    read-write (backend.probe_marker). Caller holds _lock."""
    pkey = _probe_key(dev)
    cached = _probe_cache.get(pkey)
    now = time.monotonic()
    if cached is not None:
        marker, ts, detail = cached
        if marker is not None or detail == _NO_MARKER or now - ts < PROBE_RETRY_SECONDS:
            return marker, detail
    try:
        marker = backend.probe_marker(dev)
    except DriveBusyError as exc:
        # The helper was busy with another drive: nothing is wrong with this one. Not
        # cached, so the next poll simply tries again.
        logger.info("probe of %s deferred: %s", dev.dev_path, exc)
        if cached is not None:
            return cached[0], cached[2]
        return None, _PROBE_BUSY
    except DriveError as exc:
        _probe_cache[pkey] = (None, now, f"cannot read: {exc}")
        logger.warning("cannot probe %s: %s", dev.dev_path, exc)
        return None, f"cannot read: {exc}"
    marker = _valid_marker(marker) if marker is not None else None
    detail = "" if marker else _NO_MARKER
    _probe_cache[pkey] = (marker, now, detail)
    return marker, detail


def _identify(backend, dev: DeviceInfo, drives: list, by_fs: dict, live_fs: set):
    """(kind, drive or None) for a 321-labelled device on the dock. Caller holds _lock.

    Only 'drive' is used automatically. Registration without an operator happens in one
    case: the marker was written by THIS installation for exactly this filesystem (the
    app database was lost or restored from an old copy)."""
    if dev.fs_uuid and dev.fs_uuid in _ambiguous_fs:
        return "duplicate", by_fs.get(dev.fs_uuid)
    known = by_fs.get(dev.fs_uuid) if dev.fs_uuid else None
    if known is not None:
        if serial_conflict(dev, known):
            _report_once(f"serial:{dev.key}:{known.id}", "WARNING", "DRIVE_IDENTITY_CONFLICT",
                         f"{dev.dev_path} has the filesystem of {known.name} but serial {dev.serial} instead of "
                         f"{known.serial}; it is not used until it is confirmed on the dashboard",
                         dev=dev.dev_path, drive=known.name)
            return "conflict", known
        return "drive", known

    marker, detail = _probe(backend, dev)
    if marker is None and detail == _PROBE_BUSY:
        return "unrecognized", None          # not read yet; no warning, tried again next poll
    if marker is None:
        _report_once(f"unrec:{_probe_key(dev)}", "WARNING", "DRIVE_UNRECOGNIZED",
                     f"{dev.dev_path} is labelled {dev.fs_label} but has no readable 321Backup marker"
                     + (f" ({detail})" if detail and detail != _NO_MARKER else ""),
                     dev=dev.dev_path, serial=dev.serial)
        return "unrecognized", None
    owner = next((d for d in drives if d.uuid == marker["uuid"]), None)
    if owner is not None:
        # The marker names a registered Drive but this is not its filesystem: a copied
        # marker, or that drive restored onto another SSD. Never re-point automatically.
        where = "is also in the dock" if owner.fs_uuid in live_fs else "is recorded with another filesystem"
        _report_once(f"conflict:{_probe_key(dev)}:{owner.id}", "WARNING", "DRIVE_IDENTITY_CONFLICT",
                     f"{dev.dev_path} carries the marker of {owner.name}, which {where}; it is not used "
                     "until it is confirmed on the dashboard", dev=dev.dev_path, drive=owner.name)
        return "conflict", owner
    mine = marker.get("install_id") == install_id() and marker.get("fs_uuid") and \
        marker.get("fs_uuid") == dev.fs_uuid
    if not mine:
        _report_once(f"adoptable:{_probe_key(dev)}", "WARNING", "DRIVE_ADOPTABLE",
                     f"{dev.dev_path} is a 321Backup drive ({marker.get('name')!r}) this installation does not "
                     "know; it is not used until someone adopts it on the dashboard",
                     dev=dev.dev_path, serial=dev.serial)
        return "adoptable", None
    drive = register_from_marker(dev, marker, notes="Re-registered from its marker (written by this installation).")
    drives.append(drive)
    by_fs[dev.fs_uuid] = drive
    from app.services.events import event
    event("WARNING", "DRIVE_ADOPTED",
          f"{dev.dev_path} re-registered as {drive.name} from its marker (written by this installation; "
          "the app database had no record of it)", drive=drive.name, serial=dev.serial)
    return "drive", drive


def register_from_marker(dev: DeviceInfo, marker: dict, notes: str):
    """Create the Drive row for a device whose marker was read (adoption). Caller commits."""
    from app import db
    from app.models import Drive
    name = _unique_name(str(marker.get("name") or "")[:12])
    drive = Drive(uuid=marker["uuid"], name=name, fs_uuid=dev.fs_uuid, serial=dev.serial,
                  model=dev.model, capacity_bytes=dev.size_bytes or None, present=False,
                  first_seen=datetime.utcnow(), notes=notes)
    db.session.add(drive)
    db.session.flush()
    return drive


def _marker_name(dev: DeviceInfo) -> str | None:
    """Name in the marker read by the last probe of ``dev`` (unregistered devices only)."""
    cached = _probe_cache.get(_probe_key(dev))
    marker = cached[0] if cached else None
    return str(marker.get("name") or "")[:64] if marker else None


def probed_marker(dev: DeviceInfo) -> dict | None:
    with _lock:
        cached = _probe_cache.get(_probe_key(dev))
        return dict(cached[0]) if cached and cached[0] else None


def _classify(dev: DeviceInfo, drive) -> str:
    if dev.is_321:
        return "drive" if drive is not None else "unrecognized"
    if dev.has_fs or dev.partitions:
        return "foreign"
    return "blank"


def device_kind(key: str) -> str | None:
    """Kind of a dock device in the last poll's snapshot (None if not listed)."""
    for d in _devices:
        if d.get("key") == key:
            return d.get("kind")
    return None


def is_ambiguous(drive) -> bool:
    """Two docked devices carry this drive's filesystem (a clone): nothing uses it."""
    return bool(drive.fs_uuid) and drive.fs_uuid in _ambiguous_fs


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


def mark_startup() -> None:
    """Called once at start-up: the first poll treats every drive already in the dock as
    just inserted, so drives that sat in the dock while the app was down are synced (and
    repaired if the app died while using them)."""
    global _startup_scan
    _startup_scan = True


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
    global _devices, _startup_scan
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
    reseated: list = []
    reseat_recs: list = []
    found_at_start: set[int] = set()
    snapshot: list[dict] = []
    present_keys = {d.key for d in devices}
    live_probe_keys = {_probe_key(d) for d in devices}
    # Cleared only once this poll has committed: a failed first poll must not lose the
    # start-up scan (repair and sync of drives left in the dock by a crash).
    startup = _startup_scan

    fs_count: dict[str, int] = {}
    for d in devices:
        if d.fs_uuid and d.is_321:
            fs_count[d.fs_uuid] = fs_count.get(d.fs_uuid, 0) + 1
    dup_fs = {f for f, n in fs_count.items() if n > 1}
    live_fs = set(fs_count)

    with _lock:
        for k in list(_probe_cache):
            if k not in live_probe_keys:
                del _probe_cache[k]
        _ambiguous_fs.clear()
        _ambiguous_fs.update(dup_fs)
        claimed = set(_claimed)
        mounted_ids = set(_mounted)
        still: set[str] = set()

        for dev in devices:
            drive = None
            busy = dev.key in claimed
            pin = pin_problem(dev, app)
            if pin:
                kind = "outside_dock"
                drive = by_fs.get(dev.fs_uuid) if dev.fs_uuid else None
                still.add(f"pin:{dev.key}")
                _report_once(f"pin:{dev.key}", "WARNING", "DRIVE_OUTSIDE_DOCK",
                             f"{dev.dev_path} ({dev.model or 'unknown model'}) is not on the pinned dock and is "
                             f"ignored: {pin}", dev=dev.dev_path)
            elif dev.key not in claimed and dev.is_321:
                kind, drive = _identify(backend, dev, drives, by_fs, live_fs)
                if kind == "duplicate":
                    still.add(f"dup:{dev.fs_uuid}")
                    _report_once(f"dup:{dev.fs_uuid}", "WARNING", "DRIVE_DUPLICATE",
                                 f"{fs_count[dev.fs_uuid]} devices carry the same filesystem"
                                 + (f" (that of {drive.name})" if drive else "")
                                 + ": a byte-for-byte copy is in the dock. Neither is used until one is removed",
                                 fs_uuid=dev.fs_uuid, drive=drive.name if drive else None)
            else:
                kind = _classify(dev, None) if dev.key not in claimed else "blank"
            active = drive if kind in ("drive", "duplicate") else None
            if active is not None:
                seen_ids.add(active.id)
                busy = busy or active.id in busy_ids or active.id in mounted_ids
                if not active.present:
                    inserted.append(active)
                    active.inserted_at = now     # "Which drive do I take?" rotates by this
                elif startup and active.id not in busy_ids:
                    inserted.append(active)
                    found_at_start.add(active.id)
                active.present = True
                if active.last_seen is None or now - active.last_seen >= LAST_SEEN_RESOLUTION:
                    active.last_seen = now
                rec = _mounted.get(active.id)
                dead = _released_dead.pop(active.id, None)
                if rec is not None and rec.dev is not None:
                    dead = rec.dev.dev_path if not rec.reseat_reported else None
                if dead and dead != dev.dev_path and active not in inserted:
                    # Pulled and put back between two polls while mounted: the mount
                    # pointed at the dead device name (it may already have been released
                    # by the failing job), and what it was writing is incomplete. Treat
                    # it like an unsafe removal.
                    unsafe = f"it was pulled and put back while mounted ({dead} came back as {dev.dev_path})"
                    active.unsafe_removal_at = now
                    active.unsafe_removal_detail = unsafe[:1000]
                    reseated.append((active, unsafe))
                    if rec is not None:
                        reseat_recs.append(rec)
                if active.device_path != dev.dev_path:
                    active.device_path = dev.dev_path
                if active.bay != dev.bay:
                    active.bay = dev.bay
                if dev.serial and not active.serial:
                    active.serial = dev.serial
                if dev.model and active.model != dev.model:
                    active.model = dev.model
                if active.encrypted != dev.encrypted and active.id not in _crypt_busy:
                    active.encrypted = dev.encrypted
                # Left mounted by a crash or by hand: unmount so it is safe to pull.
                if kind == "drive" and dev.mountpoint and not busy and jobs.current_job_id() is None:
                    try:
                        backend.unmount(dev)
                        dev.mountpoint = None
                        logger.info("unmounted stale mount of %s", active.name)
                    except DriveError as exc:
                        logger.warning("cannot unmount stale mount of %s: %s", active.name, exc)
            mounted_now = bool(dev.mountpoint) or (active is not None and active.id in mounted_ids)
            snapshot.append({
                "key": dev.key,
                "dev_path": dev.dev_path,
                "serial": dev.serial,
                "model": dev.model,
                "vendor": dev.vendor,
                "size_bytes": dev.size_bytes,
                "fs_type": dev.fs_type,
                "fs_label": dev.fs_label,
                "fs_uuid": dev.fs_uuid,
                "encrypted": dev.encrypted,
                "bay": dev.bay,
                "link_mbps": dev.link_mbps,
                "kind": kind,
                "pin_problem": pin,
                "drive_id": drive.id if drive is not None else None,
                "drive_name": drive.name if drive is not None else None,
                "marker_name": _marker_name(dev),
                "mounted": mounted_now,
                "busy": busy,
                "safe_to_remove": not mounted_now and not busy,
            })
        _devices = snapshot
        # Forget identity warnings for situations that are over, so they are reported
        # again if they come back.
        for k in list(_reported):
            if k.startswith(("pin:", "dup:")) and k not in still:
                _reported.discard(k)
            elif k.startswith(("conflict:", "adoptable:", "unrec:", "serial:")) and \
                    not any(pk in k for pk in live_probe_keys | present_keys):
                _reported.discard(k)

    # Presence history (usage.py): one visit per stay in the dock, with how long the
    # drive was away before it and how long it stayed.
    from app.services import usage
    away_by_id: dict[int, int | None] = {}
    stay_by_id: dict[int, int | None] = {}
    inserted_ids = {d.id for d in inserted}
    try:
        for drive in drives:
            if drive.id not in seen_ids:
                continue
            if drive.id in inserted_ids and drive.id not in found_at_start:
                away_by_id[drive.id] = usage.on_inserted(drive, now, drive.bay)
            else:
                usage.ensure_visit(drive, now, drive.bay)
    except Exception:
        logger.exception("drive poll: could not record presence history")

    removed = []
    for drive in drives:
        if drive.present and drive.id not in seen_ids:
            unsafe = _unsafe_reason(drive, busy_ids, mounted_ids)
            drive.present = False
            drive.device_path = None
            try:
                stay_by_id[drive.id] = usage.on_removed(drive, now, unsafe)
            except Exception:
                logger.exception("drive poll: could not record the removal of %s", drive.name)
            removed.append((drive, unsafe))
            if unsafe:
                drive.unsafe_removal_at = now
                drive.unsafe_removal_detail = unsafe[:1000]
            if drive.id in busy_ids:
                _job_log_for_drive(drive.id, f"{drive.name} was removed from the dock while this job was using it")
    for drive, _ in reseated:
        if drive.id in busy_ids:
            _job_log_for_drive(drive.id, f"{drive.name} was pulled and put back while this job was using it")
    db.session.commit()
    for rec in reseat_recs:
        rec.reseat_reported = True       # only once recorded: a failed commit reports it again
    if startup:
        _startup_scan = False

    if removed:
        forget_unmounted_stale(app, present_keys)
    try:
        from app.services import identify
        identify.check_poll(present_keys, set(busy_ids) | mounted_ids)
    except Exception:
        logger.exception("identify check failed")
    for drive, unsafe in removed:
        if unsafe:
            event("ERROR", "DRIVE_REMOVED_UNSAFELY",
                  f"{drive.name} was removed while it was not safe to remove ({unsafe}). What it was writing is "
                  f"incomplete: put {drive.name} back in the dock so 321Backup can check and repair it",
                  drive=drive.name)
        else:
            stay = stay_by_id.get(drive.id)
            event("INFO", "DRIVE_REMOVED", usage.removed_message(drive, stay), drive=drive.name, in_dock_s=stay)
    for drive, unsafe in reseated:
        event("ERROR", "DRIVE_REMOVED_UNSAFELY",
              f"{drive.name} was removed while it was not safe to remove ({unsafe}). What it was writing is "
              "incomplete: 321Backup will check and repair it", drive=drive.name)
        if drive not in inserted:
            # Not "inserted" (it never looked absent), so queue the repair here.
            _schedule_insert_sync(app, drive.id)
    for drive in inserted:
        if drive.id in found_at_start:
            event("INFO", "DRIVE_FOUND", f"{drive.name} is in the dock at start-up", drive=drive.name, bay=drive.bay)
        else:
            away = away_by_id.get(drive.id)
            event("INFO", "DRIVE_INSERTED", usage.inserted_message(drive, away), drive=drive.name, bay=drive.bay,
                  away_s=away)
        if is_ambiguous(drive):
            continue
        try:
            # Identity confirmed (a registered drive, not a clone): read its SMART now,
            # before the insert sync starts (never for blank/foreign devices).
            from app.services import health
            health.request(app, drive.id, "insert")
        except Exception:
            logger.exception("SMART reading of %s could not be queued", drive.name)
        if needs_repair(drive) or app.config.get("SYNC_ON_INSERT", True) or drive.encrypted \
                or drive.crypt_pending:
            _schedule_insert_sync(app, drive.id)


def _unsafe_reason(drive, busy_ids: set, mounted_ids: set) -> str | None:
    """Why pulling ``drive`` just now was not safe, or None."""
    from app.models import Job
    from app.services import jobs
    if drive.id in mounted_ids:
        from app import db
        jid = jobs.current_job_id()
        job = db.session.get(Job, jid) if jid else None
        what = f"job #{job.id} ({job.kind})" if job is not None and job.drive_id == drive.id else "the backup explorer"
        return f"it was mounted and in use by {what}"
    if drive.dirty_since is not None:
        return "it was still mounted"
    if drive.id in busy_ids:
        return "a job was waiting to use it"
    return None


def needs_repair(drive) -> bool:
    """The drive came back after an unclean removal, a crash while it was mounted, or an
    interrupted write: run the repair job before anything else uses it."""
    return bool(drive.unsafe_removal_at or drive.dirty_since or drive.repair_night_list)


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
    """Deferred part of sync-on-insert: re-check presence, queue a repair first when the
    drive needs one, then the sync. Only a QUEUED sync absorbs this one: a sync that is
    still running (the drive was pulled and put back during it) cannot finish the copy,
    so a fresh one is queued behind it."""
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
                if is_ambiguous(drive):
                    return
                try:
                    # Finish an interrupted encryption / re-key, and bring the drive's keys
                    # up to date (new headset key, new recovery passphrase), before it is used.
                    from app.services import drive_keys
                    drive_keys.queue_on_insert(app, drive)
                except Exception:
                    logger.exception("could not queue the key check of drive %s", drive_id)
                if needs_repair(drive):
                    jobs.submit("repair", "repair.run_repair", drive_id=drive_id,
                                params={"drive_id": drive_id}, trigger="insert", dedupe="queued")
                if not app.config.get("SYNC_ON_INSERT", True):
                    return
                jobs.submit("sync", "sync.run_sync", drive_id=drive_id,
                            params={"drive_id": drive_id}, trigger="insert", dedupe="queued")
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


EXPECT_FIELDS = ("serial", "size_bytes", "dev_path", "fs_uuid", "model", "kind")
# Kinds that may never be erased from the UI: a registered drive, a device whose identity
# is in doubt, a clone, or a disk that is not on the pinned dock.
NO_INIT_KINDS = ("drive", "conflict", "duplicate", "outside_dock")


def device_identity(dev: DeviceInfo, kind: str) -> dict:
    """What the operator confirmed about a device (stored in the initialize job)."""
    return {"serial": dev.serial or "", "size_bytes": int(dev.size_bytes or 0), "dev_path": dev.dev_path or "",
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
                   expect: dict | None = None, erase_foreign: bool = False,
                   encrypt: bool | None = None) -> str:
    """Job handler: wipe and format a dock device as a new 321Backup drive.

    ``expect`` is the device as the operator saw and confirmed it (serial, size,
    filesystem UUID, model, kind — see device_identity). The job may run long after
    it was queued (behind a sync) and a device key can be a bare /dev path, so the
    device is re-identified at run time and the job refuses if anything differs:
    a swapped SSD or a renamed /dev node is never wiped by mistake. The helper checks
    serial and size once more as root right before it erases anything.

    ``force`` allows re-initializing a device that carries a 321Backup filesystem;
    ``erase_foreign`` (set by the API only after the operator typed the serial) allows
    erasing a device that is not completely empty. Without it the backend refuses
    anything with a signature or non-zero data at either end."""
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
        why = pin_problem(dev, app)
        if why:
            raise DriveError(f"{dev.dev_path} is not on the pinned dock ({why}); nothing was erased")
        kind_now = device_kind(device_key) or ("drive" if (dev.is_321 and old is not None) else _classify(dev, None))
        if kind_now in ("conflict", "duplicate", "outside_dock"):
            raise DriveError(f"{dev.dev_path} is a {kind_now.replace('_', ' ')} device; resolve that first. "
                             "Nothing was erased")
        if expect is not None:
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
        from app.services import drive_keys
        if encrypt is None:
            encrypt = bool(ctx.app.config.get("ENCRYPT_NEW_DRIVES", True))
        if encrypt:
            st = drive_keys.keystore(ctx.app, fresh=True)
            if st.get("unavailable"):
                # Unknown is not "no keys": never fall back to a plaintext drive because the
                # helper was busy. Nothing has been written yet.
                raise DriveError(f"the key store could not be read ({st.get('problem')}), so {name} was not "
                                 "initialized (it would have been created unencrypted). Nothing was erased; "
                                 "try again in a minute")
            if not (st.get("headset") and st.get("recovery")):
                note = ("not encrypted: set a recovery passphrase on the Keys page first (it can be encrypted "
                        "in place later from the drive's page)")
                # A nudge once encryption is being set up (headset's key exists); quiet before that.
                (ctx.warn if st.get("headset") else ctx.info)(note)
                encrypt = False
        backend.initialize(dev, name, erase_foreign=bool(erase_foreign or force), encrypt=encrypt)
        ctx.progress(60)
        ctx.info("encrypted filesystem created (headset's key + the recovery passphrase)" if encrypt
                 else "filesystem created")

        new = _wait_for_321(backend, device_key, fs_label_for(name), ctx)
        drive = Drive(uuid=str(uuidlib.uuid4()), name=name, fs_uuid=new.fs_uuid, serial=new.serial,
                      model=new.model, first_seen=datetime.utcnow(), last_seen=datetime.utcnow(),
                      present=True, device_path=new.dev_path, bay=new.bay, notes=notes or "",
                      inserted_at=datetime.utcnow(), encrypted=new.encrypted,
                      master_key_at=datetime.utcnow() if new.encrypted else None)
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
            # Its keys and any pending encryption or re-key went with the old filesystem.
            old.crypt_pending = None
            old.crypt_error = None
            old.encrypted = False
            old.key_state = None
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
        event("INFO", "DRIVE_INITIALIZED", f"{dev.dev_path} initialized as {name}"
              + (" (encrypted)" if new.encrypted else ""),
              drive=name, serial=new.serial, fs_uuid=new.fs_uuid)
        if new.encrypted:
            try:
                drive_keys.record_state(ctx.app, drive, new)
            except Exception as exc:
                ctx.warn(f"could not read the key slots of {name}: {exc}")
        try:
            # Its first SMART reading (the baseline for later warnings and the forecast).
            from app.services import health
            health.request(ctx.app, drive.id, "insert")
        except Exception:
            logger.exception("SMART reading of %s could not be queued", name)
        gib = (drive.capacity_bytes or 0) / 1024 ** 3
        return f"initialized {name} ({gib:.1f} GiB)"
    finally:
        with _lock:
            _claimed.discard(device_key)


def _busy_other(job_id: int) -> set[int]:
    from app.models import Job
    return {j.drive_id for j in Job.query.filter(Job.status.in_(("queued", "running")),
                                                 Job.drive_id.isnot(None), Job.id != job_id).all()}
