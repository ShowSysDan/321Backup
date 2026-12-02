"""
Repair after a drive was removed too early or the app stopped while using it.

``run_repair`` (job, queued automatically by drive_manager when such a drive is
back in the dock, before its insert sync) does what is safe without a person:

  1. Mounting it runs ``e2fsck -p`` first when the last unmount was not clean
     (drive_manager._mount_new). If e2fsck cannot fix everything the job stops:
     nothing is written to that drive until someone has looked at it.
  2. Unfinished ``*.partial`` copies are removed and the database is reconciled
     with the nights folder (sync.reconcile).
  3. Nights the interrupted job was DELETING (a prune, or a bad copy removed for
     room) are deleted for good: half a deleted night is no backup, and keeping it as
     "corrupt" would make the next sync delete a good night instead (OPS-1).
  4. Nights it was WRITING (``repair_nights`` with intent "write") are re-verified in
     full; with none recorded, the newest night is. A night that fails is marked
     ``corrupt`` and KEPT: the sync queued behind this job copies it again if headset
     still has it, and the bad copy is only swapped out once the new copy is verified.
  5. The unsafe-removal mark is cleared, so the dashboard banner and the Kuma
     problem go away.

``run_fsck`` is the manual "Check & repair filesystem" action on a drive page.
"""
from __future__ import annotations

import logging
import shutil
from datetime import date

from app import db
from app.models import Drive
from app.services import drive_manager
from app.services.drives import get_backend
from app.services.drives.base import DriveError
from app.services.events import event
from app.services.jobs import JobSkipped

logger = logging.getLogger(__name__)


def run_repair(ctx, drive_id) -> str:
    from app.services import scrub, sync

    app = ctx.app
    drive = db.session.get(Drive, int(drive_id))
    if drive is None:
        raise ValueError(f"drive {drive_id} does not exist")
    if not drive.present:
        raise JobSkipped(f"{drive.name} is not in the dock")
    name = drive.name
    why = []
    if drive.unsafe_removal_at:
        why.append(f"removed too early ({drive.unsafe_removal_detail or 'while in use'})")
    if drive.dirty_since:
        why.append("not cleanly unmounted")
    intents = drive.repair_night_intents
    writing = sorted(n for n, i in intents.items() if i == "write")
    deleting = sorted(n for n, i in intents.items() if i == "delete")
    if writing:
        why.append("interrupted while writing " + ", ".join(writing))
    if deleting:
        why.append("interrupted while deleting " + ", ".join(deleting))
    if not why:
        raise JobSkipped(f"{name} needs no repair")
    removed_early = drive.unsafe_removal_at is not None
    cause = "the early removal" if removed_early else "the interruption (the app or the machine stopped)"
    ctx.warn(f"checking {name}: " + "; ".join(why))
    full_read = bool(app.config.get("FULL_READ_VERIFY", True))

    with drive_manager.mounted(app, drive, cancel_cb=ctx.check_cancel) as mp:
        ctx.info(f"{name} mounted (filesystem checked first where needed)")
        ndir = drive_manager.nights_dir(mp, create=True)
        entries = sync.reconcile(ctx, drive, ndir, remove_partials=True)
        finished: list[date] = []
        for n in deleting:
            try:
                d = date.fromisoformat(n)
            except ValueError:
                continue
            if d in entries:
                row, path = entries.pop(d)
                shutil.rmtree(path)
                db.session.delete(row)
                db.session.commit()
                finished.append(d)
                msg = (f"finished deleting {n} from {name}: it was being deleted (pruned or replaced) when "
                       f"{cause} stopped the job")
                ctx.info(msg)
                event("INFO", "NIGHT_PRUNED", msg, drive=name, night=n)
            drive_manager.mark_nights_touched(drive.id, [n], False)
        wanted: set[date] = set()
        for n in writing:
            try:
                wanted.add(date.fromisoformat(n))
            except ValueError:
                continue
        if entries and (not wanted or drive.unsafe_removal_at):
            wanted.add(max(entries))        # the newest night is always worth a look
        targets = [(d, row.id, path) for d, (row, path) in sorted(entries.items(), reverse=True) if d in wanted]
        gone = sorted(wanted - set(entries))
        for d in gone:
            ctx.info(f"{d.isoformat()} is not on {name} (the interrupted job had not finished it or was "
                     "deleting it); the next sync copies it again if headset still has it")
        res = scrub.check_nights(ctx, int(drive_id), name, targets, full_read)

    db.session.expire_all()
    drive = db.session.get(Drive, int(drive_id))
    drive.unsafe_removal_at = None
    drive.unsafe_removal_detail = None
    drive.repair_nights = None
    db.session.commit()
    summary = f"{name}: checked {len(res['checked'])} night(s)"
    if finished:
        summary += f", finished deleting {len(finished)}"
    if res["corrupt"]:
        bad = ", ".join(d.isoformat() for d in res["corrupt"])
        msg = (f"{name} repaired: {bad} damaged by {cause}, marked corrupt and kept; "
               "the sync re-copies it if headset still has it")
        ctx.warn(msg)
        event("WARNING", "DRIVE_REPAIRED", msg, drive=name)
        return summary + f", {len(res['corrupt'])} damaged (marked corrupt, re-copied by the next sync if possible)"
    event("INFO", "DRIVE_REPAIRED", f"{name} checked after "
          + ("an unclean removal" if removed_early else "an interrupted job") + ": no damage found", drive=name)
    return summary + ", no damage found"


def run_fsck(ctx, drive_id) -> str:
    """Manual 'Check & repair filesystem': e2fsck -p on the unmounted drive."""
    from app.services import jobs

    app = ctx.app
    drive = db.session.get(Drive, int(drive_id))
    if drive is None:
        raise ValueError(f"drive {drive_id} does not exist")
    if not drive.present:
        raise JobSkipped(f"{drive.name} is not in the dock")
    if drive_manager.is_mounted(drive):
        raise DriveError(f"{drive.name} is in use; wait until it is idle")
    backend = get_backend(app)
    dev = drive_manager._device_for_drive(backend.list_devices(), drive)
    if dev is None:
        raise DriveError(f"{drive.name} is not in the dock")
    ctx.info(f"running e2fsck -p on {dev.fs_device} ({drive.name}); only safe, automatic repairs are made")
    code, out = drive_manager.fsck_device(backend, drive, dev, "requested from the drive page")
    for line in (out or "").splitlines()[-20:]:
        ctx.info(f"e2fsck: {line}")
    db.session.expire_all()
    if code == 0:
        return f"{drive.name}: filesystem clean"
    # Errors were fixed: re-verify every night on the drive.
    sj = jobs.submit("scrub", "scrub.run_scrub", drive_id=drive.id,
                     params={"drive_id": drive.id, "nights": None, "due_only": False}, trigger="manual")
    ctx.warn(f"e2fsck repaired errors on {drive.name} (exit {code}); every night is re-checked by job #{sj.id}")
    return f"{drive.name}: e2fsck repaired errors (exit {code}); full re-check queued"

