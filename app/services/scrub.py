"""
Scrub: re-verify the nights already on a drive.

A scrub job (``run_scrub``) mounts the drive once and, for each night folder:

  * reads ``SHA256SUMS`` and ``manifest.json`` and checks they agree (and that
    manifest.json is the one recorded when the night was copied),
  * re-hashes every file (``integrity.verify_dir``, sizes pre-checked against
    the manifest),
  * lists every dump with ``pg_restore -l`` and, with FULL_READ_VERIFY,
    decompresses it end to end,

then sets the DriveNight to ``ok`` or ``corrupt`` with ``verified_at`` = now.
A corrupt night emits NIGHT_CORRUPT (ERROR) and is NOT deleted: the next sync
replaces it if headset still has the night. The DB is reconciled with the drive
first (same rules as sync, except unfinished ``*.partial`` copies are only
reported). A scrub of the whole drive records ``Drive.last_scrub_at``.

``due_only`` (used by the scrub that sync queues) limits the work to nights never
verified on this system or verified more than SCRUB_INTERVAL_DAYS ago.

A file that cannot be READ (I/O error, the drive pulled or a flaky bay) is not
proof that the copy is bad: the scrub then stops with "read error" and changes no
night's status. Before any night is recorded corrupt, the drive must still be in
the dock; if it is gone, the result is thrown away.
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta

from app import db
from app.models import Drive, DriveNight
from app.routes._helpers import parse_night
from app.services import drive_manager, integrity, pgtools
from app.services.drives import get_backend
from app.services.drives.base import DriveError
from app.services.events import event
from app.services.jobs import JobSkipped
from app.services.sync import (_Progress, load_manifest, manifest_databases, manifest_sha256,
                               manifest_sizes, manifest_sums, reconcile, throttled_cancel)

logger = logging.getLogger(__name__)


def verify_night(app, path: str, night: date, cancel_cb=None, progress=None,
                 full_read: bool = True, expected_manifest_sha: str | None = None) -> list[str]:
    """Check one night folder on a mounted drive. Returns problems ([] = intact)."""
    problems: list[str] = []
    manifest, mprobs = load_manifest(path, night)
    problems.extend(mprobs)
    try:
        sums = integrity.read_sums(path)
        if sums is None:
            problems.append("SHA256SUMS missing")
    except ValueError as exc:
        sums = None
        problems.append(f"SHA256SUMS malformed: {exc}")

    if manifest is not None and sums is not None and manifest_sums(manifest) != sums:
        problems.append("manifest.json and SHA256SUMS disagree")
    if manifest is not None and expected_manifest_sha:
        actual = manifest_sha256(path)
        if actual != expected_manifest_sha:
            problems.append("manifest.json differs from the one written when the night was copied")

    expected = sums if sums is not None else (manifest_sums(manifest) if manifest is not None else None)
    if expected is None:
        return problems
    sizes = manifest_sizes(manifest) if manifest is not None else None
    cb = progress.cb() if progress else None
    problems.extend(integrity.verify_dir(path, expected, cancel_cb=cancel_cb, sizes=sizes, progress_cb=cb,
                                         raise_unreadable=True))
    if progress:
        progress.advance(sum(integrity.file_sizes(path, expected).values()))

    if manifest is not None:
        dbs = manifest_databases(manifest)
    else:
        dbs = [n[:-5] for n in expected if n.endswith(".dump")]
    for dbn in dbs:
        dump = os.path.join(path, f"{dbn}.dump")
        if f"{dbn}.dump" not in expected or not os.path.isfile(dump):
            problems.append(f"{dbn}.dump listed in manifest but missing")
            continue
        try:
            pgtools.toc(app, dump)
        except pgtools.PgToolError as exc:
            problems.append(f"{dbn}.dump: pg_restore -l failed: {exc}")
            continue
        if full_read:
            try:
                pgtools.full_read(app, dump, cancel_cb=cancel_cb)
            except pgtools.PgToolError as exc:
                problems.append(f"{dbn}.dump: full read failed: {exc}")
            if progress:
                progress.advance(os.path.getsize(dump))
    return problems


class ReadFailure(Exception):
    """The drive could not be read (gone, I/O error): no night status was changed."""


def still_docked(app, drive) -> bool:
    """The device holding ``drive`` is still listed by the backend."""
    try:
        return any(d.fs_uuid == drive.fs_uuid for d in get_backend(app).list_devices()) if drive.fs_uuid else False
    except DriveError:
        return False


def check_nights(ctx, drive_id: int, name: str, targets, full_read: bool, prog=None) -> dict:
    """Verify each (night, DriveNight id, path) in ``targets`` on the mounted drive and record
    ok/corrupt. Returns {"checked": [...], "corrupt": [...], "repaired": [...]}.
    Raises ReadFailure (nothing recorded for that night) when the drive cannot be read."""
    app = ctx.app
    out = {"checked": [], "corrupt": [], "repaired": []}
    cancel_cb = throttled_cancel(ctx)
    for d, row_id, path in targets:
        ctx.check_cancel()
        ns = d.isoformat()
        row = db.session.get(DriveNight, row_id)
        was = row.status
        try:
            problems = verify_night(app, path, d, cancel_cb=cancel_cb, progress=prog,
                                    full_read=full_read, expected_manifest_sha=row.manifest_sha256)
            size, count = integrity.dir_size(path)
        except OSError as exc:
            raise ReadFailure(f"{name} could not be read while checking {ns} ({exc.strerror or exc}); "
                              "the drive was removed or has a read error. No night was marked bad: "
                              "put it back (or try another bay) and check again") from exc
        drive = db.session.get(Drive, drive_id)
        if problems and not still_docked(app, drive):
            raise ReadFailure(f"{name} left the dock while {ns} was being checked; the result is not used")
        row = db.session.get(DriveNight, row_id)
        row.verified_at = datetime.utcnow()
        row.size_bytes, row.file_count = size, count
        if problems:
            row.status = "corrupt"
            row.detail = "; ".join(problems)[:4000]
            db.session.commit()
            out["corrupt"].append(d)
            ctx.error(f"{ns} on {name} is CORRUPT: " + "; ".join(problems))
            event("ERROR", "NIGHT_CORRUPT", "; ".join(problems)[:1000], drive=name, night=ns)
        else:
            row.status = "ok"
            row.detail = ""
            if not row.manifest_sha256:
                row.manifest_sha256 = manifest_sha256(path)
            db.session.commit()
            if was != "ok":
                out["repaired"].append(d)
                ctx.info(f"{ns} on {name} verifies again (was {was})")
            else:
                ctx.info(f"{ns} on {name} ok")
        out["checked"].append(d)
    return out


def _work_bytes(path: str, full_read: bool) -> int:
    try:
        names = integrity.list_data_files(path)
    except OSError:
        return 0
    sizes = integrity.file_sizes(path, names)
    total = sum(sizes.values())
    if full_read:
        total += sum(v for k, v in sizes.items() if k.endswith(".dump"))
    return total


def run_scrub(ctx, drive_id, nights=None, due_only: bool = False) -> str:
    """Job handler: re-verify nights on a drive.

    ``nights``: optional list of 'YYYY-MM-DD' to check (default: every night on the drive).
    ``due_only``: only nights never verified here or verified > SCRUB_INTERVAL_DAYS ago."""
    app = ctx.app
    drive = db.session.get(Drive, int(drive_id))
    if drive is None:
        raise ValueError(f"drive {drive_id} does not exist")
    if not drive.present:
        raise JobSkipped(f"drive {drive.name} is not in the dock")
    name = drive.name

    wanted: set[date] | None = None
    if nights:
        if isinstance(nights, str):
            nights = [nights]
        wanted = set()
        for n in nights:
            d = parse_night(n if isinstance(n, str) else str(n))
            if d is None:
                raise ValueError(f"invalid night {n!r}")
            wanted.add(d)

    full_read = bool(app.config.get("FULL_READ_VERIFY", True))
    try:
        interval = int(app.config.get("SCRUB_INTERVAL_DAYS", 30))
    except (TypeError, ValueError):
        interval = 30
    cutoff = datetime.utcnow() - timedelta(days=interval) if interval > 0 else None

    checked: list[date] = []
    corrupt: list[date] = []
    repaired: list[date] = []
    completed = False
    with drive_manager.mounted(app, drive, cancel_cb=ctx.check_cancel) as mp:
        try:
            ndir = drive_manager.nights_dir(mp)
            entries = reconcile(ctx, drive, ndir, remove_partials=False)
            if wanted is not None:
                for d in sorted(wanted - set(entries)):
                    ctx.warn(f"{d.isoformat()} is not on {name}")
            targets = []
            for d, (row, path) in sorted(entries.items(), reverse=True):
                if wanted is not None and d not in wanted:
                    continue
                if due_only and wanted is None and row.status == "ok" and row.verified_at is not None \
                        and (cutoff is None or row.verified_at >= cutoff):
                    continue
                targets.append((d, row.id, path))
            ctx.info(f"scrubbing {len(targets)} of {len(entries)} night(s) on {name}"
                     + (" (full read on)" if full_read else ""))
            prog = _Progress(ctx, sum(_work_bytes(p, full_read) for _, _, p in targets), lo=2, hi=98)
            res = check_nights(ctx, int(drive_id), name, targets, full_read, prog)
            checked, corrupt, repaired = res["checked"], res["corrupt"], res["repaired"]
            completed = True
        finally:
            try:
                db.session.rollback()
                drive = db.session.get(Drive, int(drive_id))
                if completed:
                    drive_manager.update_space(app, drive, mp)
                if completed and wanted is None:
                    drive.last_scrub_at = datetime.utcnow()
                db.session.commit()
            except Exception:
                db.session.rollback()
                logger.exception("could not record scrub state of drive %s", name)

    summary = f"{name}: {len(checked)} night(s) checked"
    if repaired:
        summary += f", {len(repaired)} ok again"
    if corrupt:
        raise RuntimeError(f"{summary}, {len(corrupt)} CORRUPT: "
                           + ", ".join(d.isoformat() for d in corrupt))
    return summary + ", all ok"
