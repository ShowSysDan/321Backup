"""Sync / scrub jobs on simulated drives with real dumps."""
import pathlib
import json
import os
from datetime import timedelta

from app import db
from app.models import Drive, DriveNight, Event, Job
from app.services import integrity, jobs
from conftest import TODAY, apply_settings, job_log, run_job


def sync(app, drive):
    return run_job(app, "sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id})


def scrub(app, drive, nights=None):
    return run_job(app, "scrub", "scrub.run_scrub", drive_id=drive.id,
                   params={"drive_id": drive.id, "nights": nights})


def nights_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key, "fs", "321backup", "nights")


def on_drive(app, key="blue-1"):
    return sorted(os.listdir(nights_dir(app, key)))


def drive_nights(drive):
    return {r.night: r for r in DriveNight.query.filter_by(drive_id=drive.id).all()}


def flip_byte(path, offset=200):
    with open(path, "r+b") as fh:
        fh.seek(offset)
        b = fh.read(1)
        fh.seek(offset)
        fh.write(bytes([b[0] ^ 0xFF]))


def test_sync_copies_newest_first_then_skips(app, nights, initialized_drive):
    days = nights.days(3)
    nights.add(TODAY + timedelta(days=1), status="failed")          # never copied
    d = initialized_drive("Blue-1")
    job = sync(app, d)
    assert job.status == "ok", job_log(job)
    assert on_drive(app) == [n.isoformat() for n in days]
    log = job_log(job)
    copied_order = [line.split("copying ")[1][:10] for line in log.splitlines() if "copying " in line]
    assert copied_order == [n.isoformat() for n in reversed(days)], "newest first"

    for n in days:
        p = os.path.join(nights_dir(app), n.isoformat())
        assert integrity.verify_dir(p, integrity.read_sums(p)) == []
        m = json.loads(pathlib.Path(os.path.join(p, "manifest.json")).read_text())
        assert m["night"] == n.isoformat() and m["format"] == 1
        assert m["databases"] == ["ProductionDatabase", "wikijs"]
        assert set(m["toc"]) == {"ProductionDatabase", "wikijs"}
        assert set(m["files"]) == {"globals.sql", "ProductionDatabase.dump", "wikijs.dump"}
        src = os.path.join(app.config["SOURCE_ROOT"], n.isoformat(), "ProductionDatabase.dump")
        assert m["files"]["ProductionDatabase.dump"]["sha256"] == integrity.sha256_file(src)
    rows = drive_nights(d)
    assert {r.status for r in rows.values()} == {"ok"} and all(r.verified_at for r in rows.values())
    db.session.expire_all()
    d = db.session.get(Drive, d.id)
    assert d.last_sync_status == "ok" and d.used_bytes > 0 and d.free_bytes < d.capacity_bytes
    assert Event.query.filter_by(code="NIGHT_COPIED").count() == 3
    assert not os.path.exists(os.path.join(app.config["SIM_DRIVE_ROOT"], "blue-1", ".mounted"))
    assert Job.query.filter_by(kind="scrub", status="queued").count() == 1, "first scrub is due"

    again = sync(app, d)
    assert again.status == "skipped" and "nothing new" in again.summary
    assert db.session.get(Drive, d.id).last_sync_status == "skipped"


def test_small_drive_prunes_oldest(app, nights, initialized_drive):
    pad = 300_000
    days = nights.days(5, pad_bytes=pad)
    d = initialized_drive("Blue-1", size_bytes=1_200_000)
    job = sync(app, d)
    assert job.status == "ok", job_log(job)
    assert on_drive(app) == [n.isoformat() for n in days[-3:]], "the three newest fit"
    assert "2 older night(s) do not fit" in job.summary

    new = TODAY + timedelta(days=1)
    nights.add(new, pad_bytes=pad)
    job = sync(app, d)
    assert job.status == "ok", job_log(job)
    assert on_drive(app) == [n.isoformat() for n in days[-2:]] + [new.isoformat()]
    assert Event.query.filter_by(code="NIGHT_PRUNED").count() == 1
    assert days[-3] not in drive_nights(d)
    total, free = 1_200_000, db.session.get(Drive, d.id).free_bytes
    assert free >= total * 0.10, "reserve respected"


def test_newest_night_too_big_fails(app, nights, initialized_drive):
    nights.add(TODAY, pad_bytes=600_000)
    d = initialized_drive("Blue-1", size_bytes=500_000)
    job = sync(app, d)
    assert job.status == "failed" and "does not fit" in job.summary
    assert Event.query.filter_by(code="SYNC_NO_SPACE").count() == 1
    assert db.session.get(Drive, d.id).last_sync_status == "failed"


def test_scrub_detects_corruption_and_sync_replaces(app, nights, initialized_drive):
    days = nights.days(2)
    d = initialized_drive("Blue-1")
    assert sync(app, d).status == "ok"
    ok = scrub(app, d)
    assert ok.status == "ok" and "all ok" in ok.summary
    assert db.session.get(Drive, d.id).last_scrub_at is not None

    bad = os.path.join(nights_dir(app), days[1].isoformat(), "ProductionDatabase.dump")
    flip_byte(bad)
    job = scrub(app, d)
    assert job.status == "failed" and "CORRUPT" in job.summary, job_log(job)
    rows = drive_nights(d)
    assert rows[days[1]].status == "corrupt" and rows[days[0]].status == "ok"
    assert Event.query.filter_by(code="NIGHT_CORRUPT").count() == 1
    assert os.path.exists(bad), "scrub never deletes"

    job = sync(app, d)
    assert job.status == "warning", job_log(job)      # replacing a bad copy is worth a warning
    assert "replaced 1 bad copy" in job.summary
    assert Event.query.filter_by(code="NIGHT_REPLACED").count() == 1
    db.session.expire_all()
    assert drive_nights(d)[days[1]].status == "ok"
    src = os.path.join(app.config["SOURCE_ROOT"], days[1].isoformat(), "ProductionDatabase.dump")
    assert integrity.sha256_file(bad) == integrity.sha256_file(src)


def test_scrub_selected_nights_and_missing_file(app, nights, initialized_drive):
    days = nights.days(2)
    d = initialized_drive("Blue-1")
    sync(app, d)
    os.remove(os.path.join(nights_dir(app), days[0].isoformat(), "wikijs.dump"))
    job = scrub(app, d, nights=[days[1].isoformat()])
    assert job.status == "ok" and "1 night(s) checked" in job.summary
    job = scrub(app, d, nights=[days[0].isoformat()])
    assert job.status == "failed" and "missing: wikijs.dump" in job_log(job)


def test_cancel_mid_sync_leaves_no_partial(app, nights, initialized_drive, monkeypatch):
    from app.services import sync as sync_mod
    days = nights.days(3)
    d = initialized_drive("Blue-1")
    real_copy = sync_mod.integrity.copy_file
    calls = []

    def copy_then_cancel(src, dst, **kw):
        calls.append(dst)
        if len(calls) == 2:
            jobs.cancel(jobs.current_job_id())
        return real_copy(src, dst, **kw)
    monkeypatch.setattr(sync_mod.integrity, "copy_file", copy_then_cancel)
    job = sync(app, d)
    assert job.status == "cancelled", job_log(job)
    assert [n for n in on_drive(app) if n.endswith(".partial")] == []
    # Nights are finished one at a time: whatever was recorded before the cancel took
    # effect is a complete, verified copy; nothing half-done is recorded.
    recorded = drive_nights(d)
    assert len(recorded) < len(days)
    for n, r in recorded.items():
        assert r.status == "ok" and r.verified_at is not None
        assert os.path.exists(os.path.join(nights_dir(app), n.isoformat(), "manifest.json"))
    assert sorted(on_drive(app)) == sorted(n.isoformat() for n in recorded)
    monkeypatch.setattr(sync_mod.integrity, "copy_file", real_copy)

    # A crash (power cut) would leave a .partial folder: the next run removes it.
    stale = os.path.join(nights_dir(app), days[-1].isoformat() + ".partial")
    os.makedirs(stale)
    pathlib.Path(os.path.join(stale, "ProductionDatabase.dump")).write_bytes(b"half a dump")
    job = sync(app, d)
    assert job.status == "ok", job_log(job)
    assert "removed unfinished copy" in job_log(job)
    assert on_drive(app) == [n.isoformat() for n in days]


def test_verify_failure_deletes_copy(app, nights, initialized_drive, monkeypatch):
    from app.services import sync as sync_mod
    days = nights.days(2)
    d = initialized_drive("Blue-1")
    real_remount = sync_mod.drive_manager.remount

    def remount_and_corrupt(app_, drive):
        mp = real_remount(app_, drive)
        target = os.path.join(mp, "321backup", "nights", days[0].isoformat() + ".partial", "wikijs.dump")
        if os.path.exists(target):          # nights are verified one at a time
            flip_byte(target)
        return mp
    monkeypatch.setattr(sync_mod.drive_manager, "remount", remount_and_corrupt)
    job = sync(app, d)
    assert job.status == "failed", job_log(job)
    assert on_drive(app) == [days[1].isoformat()]
    assert db.session.get(Drive, d.id).last_sync_status == "partial"
    assert Event.query.filter_by(code="NIGHT_VERIFY_FAILED").count() == 1


def test_sync_drive_not_present_is_skipped(app, nights, initialized_drive):
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    d.present = False
    db.session.commit()
    assert sync(app, d).status == "skipped"


def test_no_full_read_setting(app, nights, initialized_drive):
    nights.add(TODAY)
    apply_settings(app, {"FULL_READ_VERIFY": "false"})
    d = initialized_drive("Blue-1")
    job = sync(app, d)
    assert job.status == "ok" and "full read" not in job_log(job)
