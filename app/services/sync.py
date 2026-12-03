"""
Sync: bring one 321Backup drive up to date with the nights on headset.

A sync job (``run_sync``) works on exactly one drive:

  1. ``source.scan`` refreshes the catalog; ``source.eligible_nights`` gives the
     complete & valid nights, newest first.
  2. The drive is mounted (``drive_manager.mounted``) for the rest of the job.
  3. ``reconcile`` makes the DB agree with the drive: stale ``*.partial``
     folders are removed, night folders without a DriveNight row are adopted
     from their manifest (status ok, verified_at None → the next scrub checks
     them; an unusable manifest makes them ``corrupt``), rows whose folder is
     gone are deleted.
  4. ``plan_sync`` (pure) decides what to copy and what to prune.
  5. The planned nights are then handled ONE AT A TIME, newest first:
       a. only if the drive is short of space right now: the night's own
          corrupt copy is deleted (NIGHT_REPLACED), then the nights planned
          for THIS copy are pruned (NIGHT_PRUNED; bad copies of nights headset
          no longer has go first, then the oldest) — just in time, never ahead;
       b. the night is copied into ``<night>.partial`` (chunked copy, each
          file's SHA-256 checked against the source catalog), SHA256SUMS
          written, files and folders fsync'd;
       c. the drive is unmounted and mounted again (drops the page cache so
          the following reads really come from the SSD). If that cycle is
          impossible (umount busy, device gone) the copy counts as
          unverified and is deleted — it is never re-read through the old
          mount;
       d. the copy is re-hashed, every dump listed with ``pg_restore -l``
          and, with FULL_READ_VERIFY, decompressed end to end. Only a copy
          that passed gets ``manifest.json`` and is renamed ``.partial`` →
          ``YYYY-MM-DD`` (NIGHT_COPIED).
     The FIRST copy or verify failure deletes that copy and stops the job
     (``failed``, or ``partial`` if earlier nights made it): no further
     nights are pruned or copied.
  6. A failure writing to or reading back from the drive sets ``Drive.prune_hold``. While it is set, scheduled
     and insert syncs of that drive copy only what fits WITHOUT pruning, so
     a drive (or bay) that corrupts every write cannot eat one good night per
     run. A manual sync prunes again; any night copied and verified clears
     the hold.
  7. The drive folders are opened through drive_manager.nights_dir(), which
     refuses symlinks, so a crafted SSD cannot redirect deletes or writes.
  8. Drive space and last_sync_* are recorded; a scrub job is queued when
     one is due (SCRUB_INTERVAL_DAYS).
  9. If today's 02:00 refresh is still running (it may until REFRESH_MAX_RUNNING),
     a WARNING says the drive is a night behind and ``refresh_followup`` polls
     the refresh log and queues another sync once the run has finished.

Drive layout: ``<mount>/321backup/nights/YYYY-MM-DD/`` holding the night's
files plus ``SHA256SUMS`` and ``manifest.json``::

    {"night": "2026-12-01", "source_host": "headset",
     "source_path": "/home/pgbackups/2026-12-01",
     "copied_at": "2026-12-01T08:31:02Z", "verified_at": "2026-12-01T08:40:11Z",
     "files": {"globals.sql": {"size": 1234, "sha256": "..."}, ...},
     "databases": ["ProductionDatabase"],
     "toc": {"ProductionDatabase": {"server_version": "17.2", "pg_dump_version": "17.2",
                                    "table_count": 412, "archive_created": "..."}},
     "app_version": "0.1.0", "format": 1}
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import math
import os
import re
import shutil
import socket
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from app import db
from app.models import Drive, DriveNight, SourceNight
from app.services import drive_manager, integrity, pgtools, source, usage
from app.services.drives import get_backend
from app.services.drives.base import DriveError
from app.services.events import event
from app.services.jobs import JobCancelled, JobSkipped

logger = logging.getLogger(__name__)

MANIFEST_NAME = integrity.MANIFEST_NAME
MANIFEST_FORMAT = 1
PARTIAL_SUFFIX = ".partial"
REPLACED_SUFFIX = ".replaced"   # a bad copy moved aside while its verified replacement is renamed in
BLOCK = 4096                    # ext4 block: files are rounded up to this on disk
META_OVERHEAD = 4 * BLOCK       # folder entry + SHA256SUMS + manifest.json + slack
CANCEL_CHECK_SECONDS = 2.0      # check_cancel hits the DB; do it at most this often inside copies

_NIGHT_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


# ── Planning (pure) ──────────────────────────────────────────────────────

@dataclass
class Plan:
    """Result of ``plan_sync``.

    copy     nights to copy, newest first
    prune    drive nights to delete, in the order they go: bad copies first, then oldest first
    prune_for  copy night → the prunes planned to make room for that copy (subset of ``prune``)
    skipped  (night, reason) for candidates that will not be copied
    reason   why the plan stopped early ("" when every candidate fits; "nothing new" when none)
    discard  nights whose existing bad (corrupt/partial) copy is deleted because it is re-copied
    reserve  bytes kept free: ceil(fs_total * reserve_pct / 100)
    free_after  expected free bytes after the plan has been carried out
    """
    copy: list[date] = field(default_factory=list)
    prune: list[date] = field(default_factory=list)
    prune_for: dict[date, list[date]] = field(default_factory=dict)
    skipped: list[tuple[date, str]] = field(default_factory=list)
    reason: str = ""
    discard: list[date] = field(default_factory=list)
    reserve: int = 0
    free_after: int = 0


def reserve_bytes(fs_total: int, reserve_pct) -> int:
    """ceil(fs_total * reserve_pct / 100), exact for integer percentages."""
    fs_total = max(0, int(fs_total))
    if isinstance(reserve_pct, int):
        return -(-fs_total * max(0, reserve_pct) // 100)
    return int(math.ceil(fs_total * max(0.0, float(reserve_pct)) / 100.0))


def plan_sync(fs_total: int, fs_free: int, reserve_pct, on_drive: dict[date, int],
              candidates: dict[date, int], discard: dict[date, int] | None = None,
              bad: set[date] | None = None) -> Plan:
    """Decide which candidate nights to copy and which drive nights to prune.

    Arguments (all sizes in bytes):

    * ``fs_total``, ``fs_free`` — the drive filesystem now.
    * ``reserve_pct`` — keep at least ``reserve = ceil(fs_total * pct / 100)`` free.
    * ``on_drive`` — nights on the drive that may be pruned → bytes freed by deleting them.
      Good (status ok) copies count as *present*: a candidate that is also in
      ``on_drive`` is ignored.
    * ``candidates`` — eligible source nights not (validly) on the drive → bytes the copy needs.
    * ``discard`` — nights with a bad (corrupt/partial) copy on the drive → bytes it occupies.
      Such a night is treated as absent; when it is copied again its old bytes are freed
      first (it then appears in ``Plan.discard``). A bad copy that is not re-copied stays
      (it should be passed in ``on_drive`` so it can be pruned like any other night).
    * ``bad`` — nights in ``on_drive`` whose copy is bad and will not be re-copied (e.g. a
      corrupt copy of a night headset has rotated away). They are no backup (a restore
      refuses them), so they are pruned before any good night, whatever their date.

    Rules:

    * Candidates are taken newest first. For night ``n`` with size ``need``: while
      ``free - need < reserve``, prune the oldest remaining drive night that is OLDER than
      ``n``; each prune adds its bytes to ``free``. If it then fits, copy it
      (``free -= need``); otherwise any prunes tried for ``n`` are undone (pointless
      deletions), ``n`` is skipped as "no space" and planning STOPS: an older night
      could only fit by deleting a newer one.
    * A night larger than the whole usable space (``fs_total - reserve``) is skipped
      and planning stops.
    * Invariant: every pruned GOOD night is strictly older than every copied night. If a
      candidate is not newer than a night already pruned for a newer candidate, planning
      stops there (copying it would trade a newer backup for an older one).
    * Every remaining older candidate is reported in ``skipped`` with a reason.

    Worked examples (GB = 10**9 bytes; dates written MM-DD):

    1. Room after pruning the oldest night::

           fs_total=100 GB, fs_free=30 GB, reserve_pct=10  → reserve 10 GB
           on_drive  = {11-28: 20, 11-29: 20, 11-30: 20}
           candidates = {12-01: 25}
           12-01: 30-25=5 < 10 → prune 11-28 (free 50) → 50-25=25 ≥ 10 → copy
           Plan(copy=[12-01], prune=[11-28], free_after=25 GB)

    2. Several new nights, prunes accumulate::

           fs_total=100, fs_free=50, reserve 10
           on_drive = {11-29: 20, 11-30: 20}, candidates = {12-02: 25, 12-01: 25}
           12-02: 50-25=25 ≥ 10 → copy (free 25)
           12-01: 25-25=0 < 10 → prune 11-29 (free 45) → 20 ≥ 10 → copy (free 20)
           Plan(copy=[12-02, 12-01], prune=[11-29])

    3. An old back-filled night never pushes out newer ones::

           fs_total=100, fs_free=20, reserve 10
           on_drive = {12-01: 70}, candidates = {11-20: 30}
           11-20: 20-30 < 10 and nothing on the drive is older than 11-20
           Plan(copy=[], skipped=[(11-20, "no space ...")], reason="no space for 11-20 ...")

    4. A night bigger than the drive's usable space::

           fs_total=100, fs_free=100, reserve 10 (usable 90), candidates = {12-01: 95, 11-30: 5}
           Plan(copy=[], skipped=[(12-01, "larger than ..."), (11-30, "not attempted ...")])

    5. Replacing a corrupt copy frees its bytes first::

           fs_total=100, fs_free=15, reserve 10
           on_drive = {11-30: 40}, candidates = {12-01: 30}, discard = {12-01: 30}
           12-01: free 15+30=45 → 45-30=15 ≥ 10 → copy
           Plan(copy=[12-01], discard=[12-01], prune=[])

    6. Reserve rounding: fs_total=1001 bytes, reserve_pct=10 → reserve = ceil(100.1) = 101.
    """
    discard = {d: max(0, int(v)) for d, v in (discard or {}).items()}
    on_drive = {d: max(0, int(v)) for d, v in on_drive.items()}
    reserve = reserve_bytes(fs_total, reserve_pct)
    usable = max(0, int(fs_total) - reserve)
    free = int(fs_free)
    plan = Plan(reserve=reserve)

    cands = sorted((d for d in candidates if d not in on_drive), reverse=True)
    if not cands:
        plan.reason = "nothing new"
        plan.free_after = free
        return plan

    bad = {b for b in (bad or ()) if b in on_drive}
    # Bad copies first (they hold space but restore nothing), then good nights oldest first.
    prunable = sorted(on_drive, key=lambda p: (p not in bad, p))
    pruned: list[date] = []

    def _stop(i: int, why: str, reason: str) -> None:
        plan.skipped.append((cands[i], why))
        for later in cands[i + 1:]:
            plan.skipped.append((later, f"not attempted: newer night {cands[i].isoformat()} could not be copied"))
        plan.reason = reason

    for i, n in enumerate(cands):
        need = max(0, int(candidates[n]))
        good_pruned = [p for p in pruned if p not in bad]
        if good_pruned and max(good_pruned) >= n:
            newest_pruned = max(good_pruned).isoformat()
            _stop(i, f"older than {newest_pruned}, which is pruned to make room for newer nights",
                  f"{n.isoformat()} and older would only fit by keeping them instead of newer nights")
            break
        if need > usable:
            _stop(i, f"larger ({need} bytes) than the drive's usable space ({usable} bytes)",
                  f"{n.isoformat()} ({need} bytes) is larger than the drive's usable space ({usable} bytes)")
            break
        trial_free = free + discard.get(n, 0)
        trial_pruned: list[date] = []
        avail = [p for p in prunable if (p in bad or p < n) and p not in pruned]
        while trial_free - need < reserve and avail:
            p = avail.pop(0)
            trial_pruned.append(p)
            trial_free += on_drive[p]
        if trial_free - need >= reserve:
            pruned.extend(trial_pruned)
            free = trial_free - need
            plan.copy.append(n)
            plan.prune_for[n] = trial_pruned
            if n in discard:
                plan.discard.append(n)
            continue
        short = reserve - (trial_free - need)
        _stop(i, f"no space: needs {need} bytes, {short} bytes short even after pruning every older night",
              f"no space for {n.isoformat()} ({short} bytes short after pruning every older night)")
        break

    plan.prune = sorted(pruned, key=lambda p: (p not in bad, p))
    plan.free_after = free
    return plan


# ── Drive folder helpers ─────────────────────────────────────────────────

def _parse_night_name(name: str) -> date | None:
    if not _NIGHT_NAME_RE.match(name):
        return None
    try:
        return date.fromisoformat(name)
    except ValueError:
        return None


def list_drive_dir(ndir: str, replaced: list | None = None) -> tuple[dict[date, str], list[str], list[str]]:
    """Classify entries of a drive's nights folder:
    ({night: path}, [stale *.partial paths], [unexpected entry names]).
    ``<night>.replaced`` folders (a bad copy set aside by _finalize) are appended to
    ``replaced`` when a list is given, else reported as unexpected."""
    nights: dict[date, str] = {}
    partials: list[str] = []
    unknown: list[str] = []
    try:
        with os.scandir(ndir) as it:
            entries = list(it)
    except FileNotFoundError:
        return nights, partials, unknown
    for e in sorted(entries, key=lambda x: x.name):
        is_dir = e.is_dir(follow_symlinks=False)
        if is_dir and e.name.endswith(PARTIAL_SUFFIX) and \
                _parse_night_name(e.name[: -len(PARTIAL_SUFFIX)]) is not None:
            partials.append(e.path)
            continue
        if is_dir and replaced is not None and e.name.endswith(REPLACED_SUFFIX) and \
                _parse_night_name(e.name[: -len(REPLACED_SUFFIX)]) is not None:
            replaced.append(e.path)
            continue
        d = _parse_night_name(e.name) if is_dir else None
        if d is not None:
            nights[d] = e.path
        else:
            unknown.append(e.name)
    return nights, partials, unknown


def tree_bytes(path: str) -> int:
    """Apparent size of every regular file under ``path`` (what deleting it frees, at least)."""
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
            except OSError:
                continue
            if not os.path.islink(os.path.join(root, f)):
                total += st.st_size
    return total


def _round_block(n: int) -> int:
    return -(-max(0, int(n)) // BLOCK) * BLOCK


def estimate_need(night: SourceNight) -> int:
    """Bytes a copy of ``night`` will take on the drive (block-rounded files + metadata)."""
    sizes = source.get_sizes(night)
    if sizes:
        return sum(_round_block(s) for s in sizes.values()) + META_OVERHEAD
    return int(night.size_bytes or 0) + (int(night.file_count or 0) + 1) * BLOCK + META_OVERHEAD


def _iso_z(dt: datetime | None) -> str | None:
    return dt.replace(microsecond=0).isoformat() + "Z" if dt else None


def _parse_iso_utc(value) -> datetime | None:
    """ISO string (with Z / offset / naive=UTC) → naive UTC datetime, or None."""
    if not isinstance(value, str) or not value:
        return None
    s = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _fmt_bytes(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


# ── Manifest ─────────────────────────────────────────────────────────────

def build_manifest(night: date, source_path: str, copied_at: datetime, verified_at: datetime,
                   sums: dict[str, str], sizes: dict[str, int], databases: list[str],
                   tocs: dict[str, dict], app_version: str) -> dict:
    return {
        "night": night.isoformat(),
        "source_host": socket.gethostname(),
        "source_path": source_path,
        "copied_at": _iso_z(copied_at),
        "verified_at": _iso_z(verified_at),
        "files": {n: {"size": int(sizes[n]), "sha256": sums[n]} for n in sorted(sums)},
        "databases": list(databases),
        "toc": {dbn: {"server_version": t.get("server_version"),
                      "pg_dump_version": t.get("pg_dump_version"),
                      "table_count": t.get("table_count"),
                      "archive_created": t.get("archive_created")}
                for dbn, t in sorted(tocs.items())},
        "app_version": app_version,
        "format": MANIFEST_FORMAT,
    }


def write_manifest(dir_path: str, manifest: dict) -> str:
    """Atomically write ``manifest.json`` (tmp + fsync + rename + dir fsync); returns its SHA-256."""
    data = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".manifest.", suffix=".tmp", dir=dir_path)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(dir_path, MANIFEST_NAME))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    integrity.fsync_dir(dir_path)
    return hashlib.sha256(data).hexdigest()


def manifest_sha256(dir_path: str) -> str | None:
    try:
        return integrity.sha256_file(os.path.join(dir_path, MANIFEST_NAME))
    except OSError:
        return None


def _safe_file_name(name) -> bool:
    return isinstance(name, str) and bool(name) and "/" not in name and "\\" not in name \
        and "\x00" not in name and name not in (".", "..")


def load_manifest(dir_path: str, night: date | None = None) -> tuple[dict | None, list[str]]:
    """Read and validate ``manifest.json``. Returns (manifest or None, problems)."""
    path = os.path.join(dir_path, MANIFEST_NAME)
    try:
        with open(path, "rb") as f:
            m = json.loads(f.read().decode("utf-8"))
    except FileNotFoundError:
        return None, ["manifest.json missing"]
    except (OSError, ValueError) as exc:
        return None, [f"manifest.json unreadable: {exc}"]
    if not isinstance(m, dict):
        return None, ["manifest.json is not an object"]
    problems: list[str] = []
    if m.get("format") != MANIFEST_FORMAT:
        problems.append(f"manifest.json format {m.get('format')!r} not supported")
    if night is not None and m.get("night") != night.isoformat():
        problems.append(f"manifest.json is for night {m.get('night')!r}, folder is {night.isoformat()}")
    files = m.get("files")
    if not isinstance(files, dict) or not files:
        problems.append("manifest.json lists no files")
    else:
        for name, meta in files.items():
            if not _safe_file_name(name) or not isinstance(meta, dict) \
                    or not isinstance(meta.get("size"), int) or meta["size"] < 0 \
                    or not isinstance(meta.get("sha256"), str) or not _HEX_RE.match(meta["sha256"]):
                problems.append(f"manifest.json has an invalid entry for {name!r}")
    if not isinstance(m.get("databases", []), list):
        problems.append("manifest.json databases is not a list")
    return (m if not problems else None), problems


def manifest_sums(m: dict) -> dict[str, str]:
    return {n: meta["sha256"] for n, meta in m["files"].items()}


def manifest_sizes(m: dict) -> dict[str, int]:
    return {n: int(meta["size"]) for n, meta in m["files"].items()}


def manifest_databases(m: dict) -> list[str]:
    from app.routes._helpers import DB_NAME_RE
    return [d for d in m.get("databases", []) if isinstance(d, str) and DB_NAME_RE.match(d)]


# ── Reconcile DB ↔ drive ─────────────────────────────────────────────────

def _adopt_night(drive: Drive, night: date, path: str) -> DriveNight:
    """DriveNight for a folder the DB did not know: ok (unverified) if its manifest,
    SHA256SUMS and file sizes agree; otherwise corrupt."""
    m, problems = load_manifest(path, night)
    sums = None
    try:
        sums = integrity.read_sums(path)
        if sums is None:
            problems.append("SHA256SUMS missing")
    except ValueError as exc:
        problems.append(f"SHA256SUMS malformed: {exc}")
    if m is not None and sums is not None:
        if manifest_sums(m) != sums:
            problems.append("manifest.json and SHA256SUMS disagree")
        present = set(integrity.list_data_files(path))
        if present != set(sums):
            problems.append("files on drive differ from SHA256SUMS")
        on_disk = integrity.file_sizes(path, sums)
        for n, sz in manifest_sizes(m).items():
            if on_disk.get(n) != sz:
                problems.append(f"size mismatch: {n}")
    note = ""
    if m is not None and not problems:
        # A night folder this system did not write: when headset still has that night,
        # the copy must be byte-for-byte the same, or it is another server's dump (or a
        # stale copy) under headset's date and gets replaced by the next sync.
        sn = SourceNight.query.filter_by(night=night).first()
        src_sums = source.get_sums(sn) if sn is not None and sn.present else {}
        if src_sums and not source.sums_known(sn, manifest_sums(m)):
            problems.append(f"does not match headset's {night.isoformat()} (copied from "
                            f"{m.get('source_host') or 'another server'}?); it will be replaced")
        elif m.get("source_host") and m.get("source_host") != socket.gethostname():
            note = f"; written by {m.get('source_host')}"
    size, count = integrity.dir_size(path)
    row = DriveNight(drive_id=drive.id, night=night, size_bytes=size, file_count=count, origin="adopted")
    if problems:
        row.status = "corrupt"
        row.detail = ("adopted: " + "; ".join(problems))[:4000]
    else:
        row.status = "ok"
        row.copied_at = _parse_iso_utc(m.get("copied_at"))
        row.verified_at = None
        row.manifest_sha256 = manifest_sha256(path)
        row.detail = "adopted from manifest; not yet re-verified on this system" + note
    return row


def _promote_partial(ctx, drive: Drive, ndir: str, ppath: str) -> bool:
    """A ``<night>.partial`` that already has its manifest.json was verified by the sync
    that stopped while renaming it into place (crash, drive pulled, I/O error). Re-verify
    it in full and, if it is intact and no final folder exists, rename it into place.
    Returns True when it was promoted. Never trusted blindly: the promoted folder is
    adopted like any folder found on a drive (sync never wrote a row for it)."""
    from app.services.scrub import verify_night
    night = _parse_night_name(os.path.basename(ppath)[: -len(PARTIAL_SUFFIX)])
    final = os.path.join(ndir, night.isoformat())
    if os.path.lexists(final) or not os.path.isfile(os.path.join(ppath, MANIFEST_NAME)):
        return False
    m, problems = load_manifest(ppath, night)
    if m is None or problems:
        return False
    try:
        problems = verify_night(ctx.app, ppath, night, cancel_cb=throttled_cancel(ctx),
                                full_read=bool(ctx.app.config.get("FULL_READ_VERIFY", True)))
    except OSError as exc:
        ctx.warn(f"could not re-check the unfinished copy {os.path.basename(ppath)} on {drive.name}: {exc}")
        return False
    if problems:
        ctx.warn(f"unfinished copy {os.path.basename(ppath)} on {drive.name} does not verify: "
                 + "; ".join(problems[:3]))
        return False
    os.rename(ppath, final)
    integrity.fsync_dir(ndir)
    msg = (f"{night.isoformat()} on {drive.name}: a verified copy was left unfinished (the app or the drive "
           "stopped while it was being put in place); it was re-checked and put in place")
    ctx.warn(msg)
    event("WARNING", "NIGHT_RECOVERED", msg, drive=drive.name, night=night.isoformat())
    return True


def reconcile(ctx, drive: Drive, ndir: str, remove_partials: bool = True) -> dict[date, tuple[DriveNight, str]]:
    """Make DriveNight rows match the folders in ``ndir``. Returns {night: (row, path)}.
    Commits.

    With ``remove_partials`` (sync, repair): a ``.partial`` that has a manifest (it was
    verified, then the job stopped before the rename) is re-verified and put in place;
    other ``.partial`` folders are removed. A ``.replaced`` folder (the bad copy set aside
    by _finalize) is deleted once its night has a final folder, else moved back."""
    replaced: list[str] = []
    nights, partials, unknown = list_drive_dir(ndir, replaced)
    promoted: set[date] = set()
    for p in partials:
        if remove_partials:
            if _promote_partial(ctx, drive, ndir, p):
                promoted.add(_parse_night_name(os.path.basename(p)[: -len(PARTIAL_SUFFIX)]))
                continue
            shutil.rmtree(p, ignore_errors=True)
            ctx.info(f"removed unfinished copy {os.path.basename(p)}")
        else:
            ctx.info(f"unfinished copy {os.path.basename(p)} present (the next sync removes it)")
    for rp in replaced:
        night = _parse_night_name(os.path.basename(rp)[: -len(REPLACED_SUFFIX)])
        final = os.path.join(ndir, night.isoformat())
        if not remove_partials:
            ctx.info(f"{os.path.basename(rp)} present (an old copy set aside; the next sync tidies it up)")
        elif os.path.lexists(final):
            shutil.rmtree(rp, ignore_errors=True)
            ctx.info(f"removed {os.path.basename(rp)} (an old copy already replaced by a verified one)")
        else:
            os.rename(rp, final)
            integrity.fsync_dir(ndir)
            ctx.warn(f"{night.isoformat()} on {drive.name}: its replacement was never put in place; "
                     "the previous copy was moved back")
    if remove_partials and (promoted or replaced):
        nights, _, unknown = list_drive_dir(ndir)
    for name in unknown:
        ctx.warn(f"unexpected entry in the nights folder of {drive.name}: {name} (left alone)")

    rows = {r.night: r for r in DriveNight.query.filter_by(drive_id=drive.id).all()}
    for d, r in list(rows.items()):
        if d not in nights:
            ctx.warn(f"{d.isoformat()} is recorded on {drive.name} but its folder is gone; forgetting it")
            db.session.delete(r)
        elif d in promoted:
            db.session.delete(r)            # described the copy that was replaced
            rows.pop(d)
    if promoted:
        db.session.flush()
    out: dict[date, tuple[DriveNight, str]] = {}
    for d, path in sorted(nights.items()):
        row = rows.get(d)
        if row is None:
            row = _adopt_night(drive, d, path)
            db.session.add(row)
            if row.status == "ok":
                ctx.info(f"adopted {d.isoformat()} found on {drive.name} (will be re-verified by a scrub)")
            else:
                ctx.warn(f"found {d.isoformat()} on {drive.name} without a usable manifest: {row.detail}")
        out[d] = (row, path)
    db.session.commit()
    return out


# ── Progress / cancel helpers ────────────────────────────────────────────

class _Progress:
    """Maps bytes of work onto the job's lo..hi percent band."""

    def __init__(self, ctx, total: int, lo: float = 5, hi: float = 98):
        self.ctx, self.total, self.lo, self.hi = ctx, max(1, int(total)), lo, hi
        self.done = 0

    def _emit(self, value: int) -> None:
        self.ctx.progress(self.lo + (self.hi - self.lo) * min(1.0, value / self.total))

    def cb(self):
        base = self.done
        return lambda n: self._emit(base + n)

    def advance(self, n: int) -> None:
        self.done += max(0, int(n))
        self._emit(self.done)


def throttled_cancel(ctx, interval: float = CANCEL_CHECK_SECONDS):
    """cancel_cb for tight loops: ctx.check_cancel() at most every ``interval`` seconds.
    (check_cancel expires the session, so callers commit before entering such loops.)"""
    last = [0.0]

    def cb() -> None:
        now = time.monotonic()
        if now - last[0] >= interval:
            last[0] = now
            ctx.check_cancel()
    return cb


# ── Scrub scheduling ─────────────────────────────────────────────────────

def scrub_due(app, drive: Drive) -> bool:
    """SCRUB_INTERVAL_DAYS > 0 and the drive's last scrub (or any ok night's last
    verification) is missing or older than the interval."""
    try:
        days = int(app.config.get("SCRUB_INTERVAL_DAYS", 30))
    except (TypeError, ValueError):
        days = 30
    if days <= 0:
        return False
    cutoff = datetime.utcnow() - timedelta(days=days)
    if drive.last_scrub_at is None or drive.last_scrub_at < cutoff:
        return True
    stale = DriveNight.query.filter(DriveNight.drive_id == drive.id, DriveNight.status == "ok",
                                    (DriveNight.verified_at.is_(None)) | (DriveNight.verified_at < cutoff)).first()
    return stale is not None


def _maybe_submit_scrub(ctx, drive_id: int) -> None:
    from app.services import jobs
    try:
        drive = db.session.get(Drive, drive_id)
        if drive is None or not drive.present or not scrub_due(ctx.app, drive):
            return
        job = ctx.job
        trigger = job.trigger if job is not None else "schedule"
        sj = jobs.submit("scrub", "scrub.run_scrub", drive_id=drive_id,
                         params={"drive_id": drive_id, "nights": None, "due_only": True}, trigger=trigger)
        ctx.info(f"scrub due on {drive.name}: queued job #{sj.id}")
    except Exception as exc:
        db.session.rollback()
        logger.exception("could not queue scrub for drive %s", drive_id)
        ctx.warn(f"could not queue the due scrub: {exc}")


# ── Copy / verify ────────────────────────────────────────────────────────

class _NightError(Exception):
    """One night could not be copied/verified; other nights continue."""


@dataclass
class _Pending:
    night: date
    name: str                    # "<night>.partial"
    sums: dict[str, str]
    sizes: dict[str, int]
    databases: list[str]
    source_path: str
    copied_at: datetime
    tocs: dict[str, dict] = field(default_factory=dict)


def _remove_night(ctx, drive: Drive, night: date, path: str, row: DriveNight | None,
                  code: str, level: str, why: str) -> None:
    shutil.rmtree(path)
    if row is not None:
        db.session.delete(row)
    db.session.commit()
    msg = f"deleted {night.isoformat()} from {drive.name}: {why}"
    ctx.log(msg, "INFO" if level == "INFO" else "WARNING")
    event(level, code, msg, drive=drive.name, night=night.isoformat())


def _copy_night(ctx, sn: SourceNight, ndir: str, prog: _Progress, cancel_cb) -> _Pending:
    app = ctx.app
    night = sn.night
    ns = night.isoformat()
    src = source.night_path(app, night)
    sums = source.get_sums(sn)
    if not sums:
        raise _NightError(f"{ns}: the source catalog has no checksums for this night")
    sizes = source.get_sizes(sn)
    for name in sums:
        if name not in sizes:
            sizes[name] = os.path.getsize(os.path.join(src, name))
    partial_name = ns + PARTIAL_SUFFIX
    partial = os.path.join(ndir, partial_name)
    if os.path.lexists(partial):
        shutil.rmtree(partial)
    os.mkdir(partial)
    try:
        ctx.info(f"copying {ns}: {len(sums)} file(s), {_fmt_bytes(sum(sizes.values()))}")
        for name in sorted(sums):
            digest = integrity.copy_file(os.path.join(src, name), os.path.join(partial, name),
                                         cancel_cb=cancel_cb, progress_cb=prog.cb())
            prog.advance(sizes[name])
            if digest != sums[name].lower():
                raise _NightError(f"{ns}: {name} changed on headset or was misread during the copy "
                                  "(SHA-256 differs from the catalog)")
        integrity.write_sums_file(partial, sums)
        integrity.fsync_dir(partial)
        integrity.fsync_dir(ndir)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return _Pending(night=night, name=partial_name, sums=dict(sums), sizes=sizes,
                    databases=sn.database_list, source_path=src, copied_at=datetime.utcnow())


def _verify_pending(ctx, p: _Pending, ndir: str, prog: _Progress, cancel_cb, full_read: bool) -> list[str]:
    """Re-read a copied night from the drive. Returns problems ([] = good); fills ``p.tocs``."""
    app = ctx.app
    path = os.path.join(ndir, p.name)
    problems = integrity.verify_dir(path, p.sums, cancel_cb=cancel_cb, sizes=p.sizes, progress_cb=prog.cb())
    prog.advance(sum(p.sizes.values()))
    p.tocs = {}
    if problems:
        return problems
    for dbn in p.databases:
        dump = os.path.join(path, f"{dbn}.dump")
        try:
            p.tocs[dbn] = pgtools.toc_summary(pgtools.toc(app, dump))
        except pgtools.PgToolError as exc:
            problems.append(f"{dbn}.dump: pg_restore -l failed: {exc}")
            continue
        if full_read:
            ctx.info(f"{p.night.isoformat()}: full read of {dbn}.dump")
            try:
                pgtools.full_read(app, dump, cancel_cb=cancel_cb)
            except pgtools.PgToolError as exc:
                problems.append(f"{dbn}.dump: full read failed: {exc}")
            prog.advance(p.sizes.get(f"{dbn}.dump", 0))
    return problems


def _finalize(ctx, drive: Drive, p: _Pending, ndir: str) -> None:
    path = os.path.join(ndir, p.name)
    final = os.path.join(ndir, p.night.isoformat())
    verified_at = datetime.utcnow()
    manifest = build_manifest(p.night, p.source_path, p.copied_at, verified_at, p.sums, p.sizes,
                              p.databases, p.tocs, ctx.app.config.get("APP_VERSION", ""))
    msha = write_manifest(path, manifest)
    aside = None
    if os.path.lexists(final):
        # A bad (corrupt) copy of the same night: replaced only now that the new copy has
        # been verified from the SSD. It is moved aside first and deleted only once the new
        # copy is in place, so an error (or a crash) in between never leaves neither.
        aside = final + REPLACED_SUFFIX
        if os.path.lexists(aside):
            shutil.rmtree(aside)
        os.rename(final, aside)
    try:
        os.rename(path, final)
    except BaseException:
        if aside is not None and not os.path.lexists(final):
            try:
                os.rename(aside, final)     # put the old copy back; the sync fails and retries later
            except OSError:
                logger.exception("could not move %s back", aside)
        raise
    integrity.fsync_dir(ndir)
    if aside is not None:
        shutil.rmtree(aside, ignore_errors=True)
        integrity.fsync_dir(ndir)
        msg = f"replaced the bad copy of {p.night.isoformat()} on {drive.name} with a verified fresh copy"
        ctx.warn(msg)
        event("WARNING", "NIGHT_REPLACED", msg, drive=drive.name, night=p.night.isoformat())
    size, count = integrity.dir_size(final)
    row = DriveNight.query.filter_by(drive_id=drive.id, night=p.night).first()
    if row is None:
        row = DriveNight(drive_id=drive.id, night=p.night)
        db.session.add(row)
    row.size_bytes, row.file_count = size, count
    row.copied_at, row.verified_at = p.copied_at, verified_at
    row.status, row.manifest_sha256, row.detail = "ok", msha, ""
    row.origin = "copied"
    db.session.commit()
    ns = p.night.isoformat()
    ctx.info(f"{ns} copied and verified on {drive.name} ({_fmt_bytes(size)})")
    event("INFO", "NIGHT_COPIED", f"copied {ns} to {drive.name}", drive=drive.name, night=ns)


@dataclass
class _Outcome:
    copied: list[date] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    pruned: list[date] = field(default_factory=list)
    replaced: list[date] = field(default_factory=list)
    not_copied: list[tuple[date, str]] = field(default_factory=list)


def scrub_still_docked(app, drive: Drive) -> bool:
    from app.services.scrub import still_docked
    return still_docked(app, drive)


def _source_gone(app, sn: SourceNight) -> str | None:
    """Why a failed copy is headset's doing (the night folder or one of its files went
    away during the copy, e.g. the 12-day rotation), or None."""
    src = source.night_path(app, sn.night)
    if not os.path.isdir(src):
        return "the night was removed from headset during the copy"
    for name in source.get_sums(sn):
        if not os.path.isfile(os.path.join(src, name)):
            return f"{name} was removed from headset during the copy"
    return None


def _partial_gone(ndir: str, name: str) -> bool:
    """The nights folder is readable and holds no ``name`` (an I/O error is not "gone")."""
    try:
        os.lstat(ndir)
    except OSError:
        return False
    try:
        os.lstat(os.path.join(ndir, name))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


class _NoFit(Exception):
    """The newest eligible night cannot be placed on the drive."""


def _set_prune_hold(drive_id: int, reason: str | None) -> None:
    """Record (reason) or clear (None) the drive's prune hold. Commits."""
    drive = db.session.get(Drive, drive_id)
    if drive is not None and (drive.prune_hold or None) != reason:
        drive.prune_hold = reason[:1000] if reason else None
        db.session.commit()


def _sync_mounted(ctx, drive: Drive, mp: str, eligible: list[SourceNight], out: _Outcome) -> None:
    app = ctx.app
    drive_id, name = drive.id, drive.name
    ndir = drive_manager.nights_dir(mp, create=True)     # refuses symlinked drive folders
    entries = reconcile(ctx, drive, ndir, remove_partials=True)

    src_by_night = {sn.night: sn for sn in eligible}
    ok_on = {d: tree_bytes(p) for d, (r, p) in entries.items() if r.status == "ok"}
    bad_on = {d: tree_bytes(p) for d, (r, p) in entries.items() if r.status != "ok"}
    candidates = {d: estimate_need(sn) for d, sn in src_by_night.items() if d not in ok_on}
    discard = {d: bad_on[d] for d in candidates if d in bad_on}
    on_drive = dict(ok_on)
    on_drive.update({d: v for d, v in bad_on.items() if d not in candidates})
    # Bad copies that will not be re-copied restore nothing: prune them before good nights.
    stale_bad = {d for d in bad_on if d not in candidates}

    # After a failed copy, scheduled/insert syncs must not keep deleting good nights to
    # make room for copies that keep failing (bad bay, cable, dying SSD). Only a manual
    # sync, or a night copied and verified again, lifts the hold.
    job = ctx.job
    manual = job is not None and job.trigger == "manual"
    hold = drive.prune_hold
    plan_on_drive = on_drive
    if hold and not manual:
        ctx.warn(f"pruning is paused on {name} because an earlier copy failed ({hold}); "
                 "copying only what fits without deleting nights. A manual sync resumes pruning.")
        plan_on_drive = {}
    elif hold:
        ctx.info(f"manual sync: pruning resumes on {name} (paused after: {hold})")

    backend = get_backend(app)
    total, free = backend.statvfs(mp)
    pct = app.config.get("RESERVE_PERCENT", 10)
    plan = plan_sync(total, free, pct, plan_on_drive, candidates, discard=discard, bad=stale_bad)
    # A bad copy older than every good night on the drive is the first thing to delete
    # for room, never a good night (e.g. a night left half-deleted by a crash during a
    # prune). Re-plan with such copies prunable instead of re-copied when the first plan
    # would prune a good night.
    old_bad = sorted(d for d in discard if ok_on and d < min(ok_on))
    if plan.prune and old_bad and plan_on_drive is on_drive:
        cands2 = {d: v for d, v in candidates.items() if d not in old_bad}
        disc2 = {d: v for d, v in discard.items() if d not in old_bad}
        on_drive = dict(on_drive)
        on_drive.update({d: bad_on[d] for d in old_bad})
        plan_on_drive = on_drive
        candidates, discard = cands2, disc2
        stale_bad = stale_bad | set(old_bad)
        plan = plan_sync(total, free, pct, plan_on_drive, candidates, discard=discard, bad=stale_bad)
        ctx.info("bad cop" + ("y" if len(old_bad) == 1 else "ies") + " of "
                 + ", ".join(d.isoformat() for d in old_bad)
                 + " (older than every good night) are deleted first if room is needed")
    ctx.info(f"{name}: {_fmt_bytes(total)} total, {_fmt_bytes(free)} free, reserve {pct}% "
             f"({_fmt_bytes(plan.reserve)}); {len(ok_on)} good night(s) on drive, "
             f"{len(candidates)} eligible night(s) not on it")
    out.not_copied = list(plan.skipped)
    for n, why in plan.skipped:
        ctx.info(f"not copying {n.isoformat()}: {why}")

    if not plan.copy:
        newest = eligible[0].night if eligible else None
        newest_on = max(ok_on) if ok_on else None
        if newest is not None and newest not in ok_on and (newest_on is None or newest > newest_on):
            why = plan.reason + ("; pruning is paused after a failed copy" if plan_on_drive is not on_drive else "")
            raise _NoFit(f"newest night {newest.isoformat()} does not fit on {name}: {why}")
        if not eligible:
            raise JobSkipped("no eligible nights on headset")
        raise JobSkipped("nothing new" if not candidates else f"nothing new that fits ({plan.reason})")

    ctx.info("plan: copy " + ", ".join(d.isoformat() for d in plan.copy)
             + ("; prune up to " + ", ".join(d.isoformat() for d in plan.prune) if plan.prune else "")
             + f"; expected free afterwards {_fmt_bytes(plan.free_after)}")

    full_read = bool(app.config.get("FULL_READ_VERIFY", True))
    copy_bytes = sum(sum(source.get_sizes(src_by_night[d]).values()) or (src_by_night[d].size_bytes or 0)
                     for d in plan.copy)
    dump_bytes = 0
    if full_read:
        for d in plan.copy:
            sz = source.get_sizes(src_by_night[d])
            dump_bytes += sum(v for k, v in sz.items() if k.endswith(".dump"))
    prog = _Progress(ctx, copy_bytes * 2 + dump_bytes)
    cancel_cb = throttled_cancel(ctx)
    cur_mp = mp

    def fail(d: date, msg: str, code: str, drive_fault: bool = True) -> None:
        if drive_fault and not scrub_still_docked(app, drive):
            # Not a bad drive: it was pulled out. Say so plainly, and do not pause pruning.
            msg = (f"{name} was removed from the dock during the copy — {d.isoformat()} on {name} is "
                   f"incomplete. Put {name} back in the dock to repair it ({msg})")
            code, drive_fault = "DRIVE_REMOVED_DURING_JOB", False
        out.failures.append(msg[:2000])
        ctx.error(msg)
        event("ERROR", code, msg[:1000], drive=name, night=d.isoformat())
        if drive_fault:     # writing to / reading back from this drive went wrong
            _set_prune_hold(drive_id, f"{d.isoformat()} failed on {datetime.utcnow():%Y-%m-%d %H:%M} UTC: {msg}"[:1000])
        ctx.error("stopping this sync: no more nights are pruned or copied after a failure")

    # One night at a time: make room just in time, copy, remount, verify, finalize.
    # The first failure stops the job, so a failing drive loses at most the nights
    # pruned for that one copy (and with the prune hold, nothing more on later runs).
    for d in plan.copy:
        ctx.check_cancel()
        ns = d.isoformat()
        need = candidates[d]
        _, free_now = backend.statvfs(cur_mp)
        if d in plan.discard and free_now - need < plan.reserve:
            # The plan counts d's own bad copy as freed before any prune, so it goes
            # first: deleting good nights while a useless copy keeps its space would
            # lose them for nothing if this copy then fails. The bad copy is only
            # removed early when space is short; otherwise it stays until the new
            # copy has passed.
            row, path = entries[d]
            drive_manager.mark_nights_touched(drive_id, [d], True, intent="delete")
            _remove_night(ctx, drive, d, path, row, "NIGHT_REPLACED", "WARNING",
                          f"bad copy ({row.status}) removed to make room for a fresh copy")
            drive_manager.mark_nights_touched(drive_id, [d], False)
            out.replaced.append(d)
            _, free_now = backend.statvfs(cur_mp)
        # Only the prunes planned for THIS copy: those planned for later (older) copies
        # must stay until those copies are actually reached.
        own_prunes = list(plan.prune_for.get(d, ()))
        while own_prunes and free_now - need < plan.reserve:
            ctx.check_cancel()
            p = own_prunes.pop(0)
            row, path = entries[p]
            drive_manager.mark_nights_touched(drive_id, [p], True, intent="delete")
            if row.status == "ok":
                why = "oldest night pruned to make room"
            elif p in old_bad:
                why = f"bad copy ({row.status}) older than every good night, deleted to make room"
            else:
                why = f"bad copy ({row.status}) of a night headset no longer has, deleted to make room"
            _remove_night(ctx, drive, p, path, row, "NIGHT_PRUNED", "INFO", why)
            drive_manager.mark_nights_touched(drive_id, [p], False)
            out.pruned.append(p)
            _, free_now = backend.statvfs(cur_mp)
        if free_now - need < plan.reserve:
            why = (f"needs {_fmt_bytes(need)}, only {_fmt_bytes(free_now)} free with a "
                   f"{_fmt_bytes(plan.reserve)} reserve")
            ctx.warn(f"not copying {ns}: {why}")
            out.not_copied.append((d, why))
            if not out.copied:
                raise _NoFit(f"night {ns} does not fit on {name}: {why}")
            break

        drive_manager.mark_nights_touched(drive_id, [d], True)
        pending = None
        try:
            try:
                pending = _copy_night(ctx, src_by_night[d], ndir, prog, cancel_cb)
            except _NightError as exc:          # the source changed or has no sums: not the drive's fault
                fail(d, str(exc), "NIGHT_COPY_FAILED", drive_fault=False)
                break
            except (OSError, pgtools.PgToolError) as exc:
                gone = _source_gone(app, src_by_night[d])
                if gone:
                    fail(d, f"{ns}: {gone}; it was not copied", "NIGHT_COPY_FAILED", drive_fault=False)
                elif isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
                    # A full drive is a planning problem, not a bad drive: no prune hold.
                    free_now = 0
                    try:
                        _, free_now = backend.statvfs(cur_mp)
                    except Exception:
                        pass
                    fail(d, f"{name} is full: {exc.strerror or exc} while copying {ns} ({_fmt_bytes(free_now)} "
                            f"free now, {_fmt_bytes(need)} were expected to fit). The unfinished copy was removed; "
                            "the next sync plans again with the real free space", "SYNC_NO_SPACE", drive_fault=False)
                else:
                    fail(d, f"{ns}: copy failed: {exc}", "NIGHT_COPY_FAILED")
                break
        finally:
            # _copy_night removes its .partial on every failure (cancel included). With
            # nothing left on the drive, a 'write' repair mark would only keep the drive
            # from being offered to take until it is re-inserted. It stays whenever that
            # cannot be proven: the drive was pulled or cannot be read (the .partial may
            # still be on it).
            if pending is None and _partial_gone(ndir, ns + PARTIAL_SUFFIX) and scrub_still_docked(app, drive) \
                    and drive_manager.mount_alive(app, drive_id):
                drive_manager.mark_nights_touched(drive_id, [d], False)

        partial = os.path.join(ndir, pending.name)
        try:
            ctx.info(f"{ns}: flushed; remounting {name} to verify from the SSD")
            try:
                cur_mp = drive_manager.remount(app, drive)
                ndir = drive_manager.nights_dir(cur_mp)
                partial = os.path.join(ndir, pending.name)
            except DriveError as exc:
                # Never verify through the old mount: the reads would come from the
                # page cache, not the SSD. Unverified means not copied.
                fail(d, f"{ns}: could not remount {name} to verify the copy ({exc}); "
                        "the copy is discarded", "NIGHT_VERIFY_FAILED")
                break
            ctx.info(f"verifying {ns} on {name}")
            problems = _verify_pending(ctx, pending, ndir, prog, cancel_cb, full_read)
            if problems:
                fail(d, f"{ns}: verification failed on {name}: " + "; ".join(problems), "NIGHT_VERIFY_FAILED")
                break
            if d in plan.discard and d not in out.replaced:
                out.replaced.append(d)      # the bad copy is swapped out by _finalize
            _finalize(ctx, drive, pending, ndir)
            partial = None
            out.copied.append(d)
            _set_prune_hold(drive_id, None)
        finally:
            if partial is not None:      # failed, cancelled or aborted before it was finalized
                shutil.rmtree(partial, ignore_errors=True)
            if partial is None or not os.path.lexists(partial):
                drive_manager.mark_nights_touched(drive_id, [d], False)


# ── Waiting for a refresh that overruns the daily sync ──────────────────

REFRESH_WAIT_MINUTES = 15
_refresh_waits: set[int] = set()        # drive ids with a follow-up sync pending
_refresh_waits_day: dict[int, str] = {}  # drive id → the day it was armed (a lost one-shot expires)
_refresh_waits_lock = threading.Lock()


def _today_refresh_running(app, eligible: list[SourceNight]) -> str | None:
    """Today's night (YYYY-MM-DD) when the 02:00 refresh is still writing it and it is newer
    than every eligible night, before REFRESH_MAX_RUNNING (after that it is a dead run that
    watchdog.refresh_problem reports); else None."""
    from app.services import watchdog
    now = watchdog._now()
    if now.time() >= watchdog.REFRESH_MAX_RUNNING:
        return None
    today = now.date()
    if eligible and eligible[0].night >= today:
        return None
    try:
        status = source.refresh_log_statuses(app).get(today.isoformat())
    except Exception:
        logger.exception("could not read the refresh log")
        return None
    return today.isoformat() if status == "running" else None


def _arm_refresh_wait(app, drive_id: int, delay_minutes: int = REFRESH_WAIT_MINUTES) -> bool:
    from app.services import scheduler
    run_at = datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)
    try:
        scheduler.schedule_once(app, run_at, refresh_followup, [app, drive_id])
        return True
    except Exception as exc:
        logger.warning("could not schedule the follow-up sync of drive %s: %s", drive_id, exc)
        return False


def wait_for_refresh(app, drive_id: int, name: str, night: str, ctx=None) -> None:
    """The 02:00 refresh is still running: re-sync this drive once it has finished, so the
    night is copied the same day instead of leaving the drive a night behind until the
    next daily sync (or an offsite take)."""
    with _refresh_waits_lock:
        # A one-shot dropped by the scheduler (misfire, shutdown) never discards its entry:
        # one armed on an earlier day no longer counts.
        if drive_id in _refresh_waits and _refresh_waits_day.get(drive_id) == night:
            return
        _refresh_waits.add(drive_id)
        _refresh_waits_day[drive_id] = night
    armed = _arm_refresh_wait(app, drive_id)
    if not armed:
        with _refresh_waits_lock:
            _refresh_waits.discard(drive_id)
    msg = (f"{name} is a night behind: today's 02:00 refresh ({night}) is still running, so {night} "
           "could not be copied yet; " + (f"{name} is synced again once the refresh has finished "
                                          f"(re-checking every {REFRESH_WAIT_MINUTES} min)" if armed else
                                          "no follow-up sync could be scheduled: run Sync once it has finished"))
    if ctx is not None:
        ctx.warn(msg)
    event("WARNING", "SYNC_WAITING_FOR_REFRESH", msg, drive=name, night=night)


def refresh_followup(app, drive_id: int) -> None:
    """Scheduled after a sync found today's refresh still running: keep polling the
    refresh log (cheap) while it runs, then queue a sync of the drive. The drive's
    _refresh_waits entry is dropped on every exit except a successful re-arm (an
    exception here is swallowed by the scheduler and must not disable the follow-up)."""
    rearmed = False
    try:
        rearmed = _refresh_followup(app, int(drive_id))
    finally:
        if not rearmed:
            with _refresh_waits_lock:
                _refresh_waits.discard(int(drive_id))


def _refresh_followup(app, drive_id: int) -> bool:
    from app.services import drive_manager, jobs, watchdog
    drive = db.session.get(Drive, int(drive_id))
    name = drive.name if drive is not None else f"drive {drive_id}"
    now = watchdog._now()
    today = now.date().isoformat()
    try:
        status = source.refresh_log_statuses(app).get(today)
    except Exception:
        logger.exception("could not read the refresh log")
        status = None
    if status == "running" and now.time() < watchdog.REFRESH_MAX_RUNNING:
        if _arm_refresh_wait(app, drive_id):
            return True
    with _refresh_waits_lock:
        _refresh_waits.discard(drive_id)
    if status == "running":
        event("WARNING", "SYNC_BEHIND",
              f"{name} stays a night behind: today's 02:00 refresh ({today}) has still not finished, "
              f"so {today} was not copied", drive=name, night=today)
        return False
    if drive is None or not drive.present or drive_manager.is_ambiguous(drive):
        event("WARNING", "SYNC_BEHIND",
              f"{name} was not synced after today's refresh finished: it is no longer in the dock "
              f"(or its identity is in doubt); it may not hold {today}", drive=name, night=today)
        return False
    # A sync already running may have scanned before the night was done: queue a new one.
    jobs.submit("sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id},
                trigger="schedule", dedupe="queued")
    logger.info("today's refresh finished; sync of %s queued", name)
    return False


def run_sync(ctx, drive_id) -> str:
    """Job handler: copy every new eligible night onto one drive (see module docstring)."""
    app = ctx.app
    drive = db.session.get(Drive, int(drive_id))
    if drive is None:
        raise ValueError(f"drive {drive_id} does not exist")
    if not drive.present:
        raise JobSkipped(f"drive {drive.name} is not in the dock")
    name = drive.name
    job = ctx.job
    trigger = job.trigger if job is not None else None
    usage.start_streak(drive.id, trigger)
    if trigger == "retry":
        ctx.info(f"automatic retry {drive.sync_retry_count or '?'} of an unfinished sync "
                 f"(last problem: {drive.sync_retry_reason or 'unknown'})")

    ctx.info("checking source nights on headset")
    source.scan(app, ctx=ctx)
    db.session.commit()
    eligible = source.eligible_nights(app)
    ctx.info(f"{len(eligible)} eligible night(s) on headset"
             + (f", newest {eligible[0].night.isoformat()}" if eligible else ""))
    ctx.progress(5)
    ctx.check_cancel()

    out = _Outcome()
    status = "failed"
    result_exc: BaseException | None = None
    retryable = True            # another try can fix it (see usage.after_sync)
    try:
        with drive_manager.mounted(app, drive, cancel_cb=ctx.check_cancel) as mp:
            try:
                _sync_mounted(ctx, drive, mp, eligible, out)
            finally:
                try:
                    db.session.rollback()
                    drive = db.session.get(Drive, int(drive_id))
                    drive_manager.update_space(app, drive, mp)
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    logger.exception("could not record space of drive %s", name)
        status = ("partial" if out.copied else "failed") if out.failures else "ok"
    except JobSkipped as exc:
        status, result_exc = "skipped", exc
    except JobCancelled as exc:
        status, result_exc = None, exc
    except _NoFit as exc:
        # The plan, not the drive: the same nights would not fit on a retry either.
        status, result_exc, retryable = "failed", RuntimeError(str(exc)), False
        event("ERROR", "SYNC_NO_SPACE", str(exc), drive=name)
    except Exception as exc:
        status, result_exc = "failed", exc
        if drive.fs_uuid and not scrub_still_docked(app, drive):
            msg = (f"{name} was removed from the dock during the sync; what it was writing is incomplete. "
                   f"Put {name} back in the dock to repair it ({type(exc).__name__}: {exc})")
            event("ERROR", "DRIVE_REMOVED_DURING_JOB", msg[:1000], drive=name)
            result_exc = RuntimeError(msg)

    db.session.rollback()
    drive = db.session.get(Drive, int(drive_id))
    if drive is not None and status is not None:
        drive.last_sync_at = datetime.utcnow()
        drive.last_sync_status = status
        db.session.commit()
    try:
        reason = (out.failures[0] if out.failures else
                  (f"{result_exc}" if result_exc is not None and status != "skipped" else status or ""))
        usage.after_sync(app, int(drive_id), status, retryable=retryable, reason=str(reason)[:1000],
                         trigger=trigger)
    except Exception:
        db.session.rollback()
        logger.exception("could not plan the sync retry of drive %s", name)
    if status is not None:
        _maybe_submit_scrub(ctx, int(drive_id))
        try:
            running = _today_refresh_running(app, eligible)
            if running:
                wait_for_refresh(app, int(drive_id), name, running, ctx=ctx)
        except Exception:
            db.session.rollback()
            logger.exception("could not arrange the follow-up sync of drive %s", name)
    if result_exc is not None:
        raise result_exc

    parts = []
    if out.copied:
        parts.append("copied " + ", ".join(d.isoformat() for d in sorted(out.copied, reverse=True)))
    if out.pruned:
        parts.append(f"pruned {len(out.pruned)}")
    if out.replaced:
        parts.append(f"replaced {len(out.replaced)} bad cop{'y' if len(out.replaced) == 1 else 'ies'}")
    if out.not_copied:
        parts.append(f"{len(out.not_copied)} older night(s) do not fit")
    summary = f"{name}: " + ("; ".join(parts) or "no changes")
    if out.failures:
        raise RuntimeError(f"{name}: {len(out.failures)} night(s) failed ({out.failures[0][:200]}); "
                           + "; ".join(parts))
    return summary
