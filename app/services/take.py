"""
"Which drive do I take?" — pick the SSD someone should take off-site right now.

A drive qualifies when it is a registered 321Backup drive in the dock, its identity
is not in question, SMART does not say it is failing (health.py), it is safe to
remove (no job using or waiting for it, not mounted), no encryption or new master key
is pending on it (until one finishes only headset's key opens it), it needs no repair, its last
sync did not fail, pruning is not paused (prune_hold), and its newest night copy is
good. A chosen drive with another SMART error gets a warning.

Among the qualifying drives, one that holds headset's newest valid night (up to
date) is preferred; among those, the one that has been in the dock the longest
(Drive.inserted_at), so drives rotate and the one that just came back stays to
receive tonight's copy. If none is up to date, the best older one is offered
with a warning — unless a drive that holds the newest night is only busy for now
(copying, being verified, mounted, just plugged in): then the answer is to wait
for that drive ("wait_for"), with the older one as the fallback. Taking the last
drive in the dock that can receive tonight's copy is allowed but warned about.

suggest(app) returns a JSON-able dict (see GET /api/take-suggestion).
"""
from __future__ import annotations

from datetime import datetime, timedelta

_EPOCH = datetime(1970, 1, 1)
SETTLE_MARGIN_SECONDS = 15     # after INSERT_SETTLE_SECONDS, the insert sync is queued within a poll


def _newest_source_night():
    from app.models import SourceNight
    sn = (SourceNight.query.filter(SourceNight.valid.is_(True), SourceNight.present.is_(True))
          .order_by(SourceNight.night.desc()).first())
    return sn.night if sn is not None else None


def _job_text(job) -> str:
    return {"sync": "a copy", "scrub": "a verify", "repair": "a repair", "fsck": "a filesystem check",
            "verify_restore": "a verify restore", "restore": "a restore", "keys": "a key check",
            "encrypt": "an encryption", "rekey": "a new master key", "erase": "a crypto-erase"}.get(job.kind, f"a {job.kind} job")


def _int(app, key: str, default: int) -> int:
    try:
        return int(app.config.get(key, default))
    except (TypeError, ValueError):
        return default


def _check(app, drive, dev: dict | None, source_newest, mounted: bool, busy_ids: set[int]) -> dict:
    """One present drive → {"ok", "stale", "reason", "newest_night", "newest_ok", "wait", "can_sync"}.
    "wait": it is only busy for now; "can_sync": it can receive tonight's copy."""
    from app.models import Job
    from app.services import drive_manager

    ok_nights = [n.night for n in drive.nights if n.status == "ok"]
    newest_ok = max(ok_nights) if ok_nights else None
    newest_any = drive.nights[0] if drive.nights else None        # relationship is ordered newest first
    out = {"ok": False, "stale": False, "reason": "", "newest_night": newest_ok.isoformat() if newest_ok else None,
           "newest_ok": newest_ok, "wait": False,
           "can_sync": bool(dev is not None and dev.get("kind") == "drive" and not drive.fsck_problem
                            and drive.last_sync_status != "failed")}

    def no(reason: str, wait: bool = False) -> dict:
        out["reason"] = reason
        out["wait"] = wait
        return out

    running = Job.query.filter(Job.drive_id == drive.id, Job.status == "running").first()
    if running is not None:
        return no("copying now" if running.kind == "sync" else f"{_job_text(running)} is running on it now", True)
    if dev is None:
        return no("not seen by the last dock check; wait a few seconds", True)
    kind = dev.get("kind")
    if kind == "duplicate":
        return no("a byte-for-byte copy of it is also in the dock; neither is used until one is removed")
    if kind == "conflict":
        return no("its identity is in question; resolve it on the dashboard first")
    if kind == "outside_dock":
        return no("not on the pinned dock")
    if kind != "drive":
        return no("not recognised as this drive")
    if drive.crypt_pending == "encrypt_req":
        return no("its encryption is scheduled and starts in the dock; wait for it (or cancel it on its page)", True)
    if drive.crypt_pending:
        # cryptsetup puts only headset's key on the new master key until it has finished:
        # the paper recovery passphrase cannot open an off-site copy in this state.
        what = "encryption" if drive.crypt_pending == "encrypt" else "new master key"
        return no(f"its {what} has not finished — only headset's key opens it until then; "
                  "it resumes in the dock", True)
    if drive.smart_passed is False and app.config.get("SMART_ENABLED", True):
        return no("SMART says this SSD is failing — replace this drive; do not rely on it as the off-site copy")
    stale = bool(source_newest and (newest_ok is None or newest_ok < source_newest))
    queued = Job.query.filter(Job.drive_id == drive.id, Job.status == "queued").order_by(Job.id).first()
    if queued is not None:
        if stale and queued.kind == "sync":
            return no(f"newest night {out['newest_night'] or 'none'} is older than headset's "
                      f"{source_newest.isoformat()} — a copy is queued", True)
        return no(f"{_job_text(queued)} is queued for it", True)
    if drive.id in busy_ids or mounted or dev.get("busy") or dev.get("mounted"):
        return no("in use (mounted); wait, or press Eject on its card", True)
    # Just plugged in: the insert sync (or repair) is queued after INSERT_SETTLE_SECONDS and
    # then mounts the drive; until then no Job row marks it busy.
    settle = _int(app, "INSERT_SETTLE_SECONDS", 30)
    if (settle > 0 and drive.inserted_at is not None
            and (app.config.get("SYNC_ON_INSERT", True) or drive_manager.needs_repair(drive))
            and datetime.utcnow() - drive.inserted_at < timedelta(seconds=settle + SETTLE_MARGIN_SECONDS)):
        return no("just put in the dock; a copy to it starts by itself in a few seconds — wait for it", True)
    if drive_manager.needs_repair(drive):
        return no("needs a repair first (it was removed early or not cleanly unmounted); it runs by itself")
    if drive.fsck_problem:
        return no("its filesystem needs a repair")
    if drive.prune_hold:
        return no("had copy errors (pruning is paused); check the drive before taking it")
    if drive.last_sync_status == "failed":
        return no("its last sync failed")
    if newest_ok is None:
        return no("holds no good night yet")
    if newest_any is not None and newest_any.status != "ok" and newest_any.night >= newest_ok:
        return no(f"its newest night {newest_any.night.isoformat()} is {newest_any.status}; "
                  "the next sync replaces it")
    out["ok"] = True
    out["stale"] = stale
    if stale:
        out["reason"] = (f"newest night {out['newest_night']} is older than headset's "
                         f"{source_newest.isoformat()}")
    return out


def _waiting_up_to_date(rows, source_newest) -> dict | None:
    """A present drive that holds headset's newest night but is only busy for now."""
    if not source_newest:
        return None
    for d, _dev, r in rows:
        if r["wait"] and r["newest_ok"] is not None and r["newest_ok"] >= source_newest:
            return {"id": d.id, "name": d.name, "bay": d.bay, "reason": r["reason"]}
    return None


def suggest(app) -> dict:
    from app.models import Drive
    from app.services import drive_manager, jobs

    source_newest = _newest_source_night()
    devices = {d.get("drive_id"): d for d in drive_manager.current_devices() if d.get("drive_id")}
    busy_ids = jobs.busy_drive_ids()
    present = Drive.query.filter(Drive.present.is_(True)).order_by(Drive.name).all()

    rows = []
    for drive in present:
        dev = devices.get(drive.id)
        r = _check(app, drive, dev, source_newest, drive_manager.is_mounted(drive), busy_ids)
        rows.append((drive, dev, r))

    candidates = [(d, dev, r) for d, dev, r in rows if r["ok"]]
    # Up to date first; then longest in the dock (inserted_at None = since before 0.2.3); then name.
    candidates.sort(key=lambda t: (t[2]["stale"], t[0].inserted_at or _EPOCH, t[0].name.lower()))

    result = {
        "drive": None,
        "source_newest": source_newest.isoformat() if source_newest else None,
        "present": len(present),
        "reason": "",
        "warnings": [],
        "others": [],
        "wait_for": None,
    }
    chosen = candidates[0] if candidates else None
    for drive, dev, r in rows:
        if chosen is not None and drive.id == chosen[0].id:
            continue
        result["others"].append({"drive_id": drive.id, "name": drive.name, "bay": drive.bay,
                                 "ok": r["ok"], "newest_night": r["newest_night"],
                                 "reason": (f"{drive.name}: " + (r["reason"] or "also fine to take"))})
    if chosen is None:
        if not present:
            result["reason"] = "No 321Backup drive is in the dock."
        else:
            result["reason"] = "No drive in the dock is ready to take right now."
            w = _waiting_up_to_date(rows, source_newest)
            if w is not None:
                result["wait_for"] = w
                result["reason"] += (f" Wait for {w['name']}: it holds headset's newest night "
                                     f"({result['source_newest']}) and is only busy ({w['reason']}). "
                                     "Ask again when it is done.")
        return result

    drive, dev, r = chosen
    since = drive.inserted_at
    result["drive"] = {"id": drive.id, "name": drive.name, "bay": (dev or {}).get("bay") or drive.bay,
                       "device_key": (dev or {}).get("key"), "dev_path": (dev or {}).get("dev_path"),
                       "newest_night": r["newest_night"],
                       "inserted_at": since.isoformat() + "Z" if since else None,
                       "up_to_date": not r["stale"]}
    if r["stale"]:
        # A drive that has the newest night but is only busy for now beats an older one.
        w = _waiting_up_to_date(rows, source_newest)
        if w is not None:
            result["wait_for"] = w
            result["reason"] = (f"Wait for {w['name']} if you can: it holds headset's newest night "
                                f"({result['source_newest']}) and is only busy ({w['reason']}). "
                                f"Ask again when it is done. If you cannot wait, take {drive.name} "
                                f"(newest night {r['newest_night']}).")
        else:
            result["reason"] = (f"Take {drive.name}. No drive holds headset's newest night "
                                f"({result['source_newest']}); {drive.name} has {r['newest_night']}.")
            result["warnings"].append(f"{drive.name}: {r['reason']}. If you can wait, press Sync now on its "
                                      "page first.")
    else:
        why = "it holds the newest night" + (f" ({r['newest_night']})" if r["newest_night"] else "")
        # The runner-up among the up-to-date drives: "longest" is only true when the time differs.
        runner = next((c for c in candidates[1:] if not c[2]["stale"]), None)
        if (runner is not None and drive.inserted_at is not None
                and runner[0].inserted_at != drive.inserted_at):
            why += " and has been in the dock the longest"
        result["reason"] = f"Take {drive.name}: {why}."
    if drive.smart_verdict == "fail" and app.config.get("SMART_ENABLED", True):
        result["warnings"].append(f"{drive.name} has a SMART error ({drive.smart_summary or 'see its page'}). "
                                  "Its copy is verified, but replace the drive soon.")
    if len(present) == 1:
        result["warnings"].append(f"{drive.name} is the only drive in the dock — taking it leaves nothing "
                                  "to copy tonight. Bring another drive back first if you can.")
    elif not any(rr["can_sync"] for d, _dv, rr in rows if d.id != drive.id):
        result["warnings"].append(f"{drive.name} is the only drive in the dock that can take tonight's copy "
                                  "(the others need attention, see below) — taking it leaves nothing to copy "
                                  "to tonight. Fix or bring back another drive first if you can.")
    return result
