"""Scenario tests D: recovering a drive that was damaged by an early removal.

e2fsck -p runs automatically before mounting a drive that was not cleanly unmounted
and on request ("Check & repair filesystem"); a drive whose filesystem e2fsck could
not fix is not used; damaged nights are marked corrupt, kept, and re-copied from
headset when possible; a bad copy is only replaced once its replacement verified."""
import pathlib
import os
from datetime import datetime, timedelta

import pytest

from app import db
from app.models import Drive, DriveNight, Event, Job
from app.services import drive_manager, jobs, kuma
from app.services import sync as sync_mod
from app.services.drives import get_backend
from app.services.drives.base import DriveError
from conftest import TODAY, job_log, run_job


def sim_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key)


def night_dir(app, night, key="blue-1"):
    return os.path.join(sim_dir(app, key), "fs", "321backup", "nights", night.isoformat())


def sync(app, drive, trigger="manual"):
    job = jobs.submit("sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id},
                      trigger=trigger, dedupe=False)
    jobs.run_job_now(app, job.id)
    db.session.expire_all()
    return db.session.get(Job, job.id)


def corrupt_file(path, offset=300):
    with open(path, "r+b") as fh:
        fh.seek(offset)
        b = fh.read(1)
        fh.seek(offset)
        fh.write(bytes([b[0] ^ 0xFF]))


def test_dirty_drive_is_checked_before_it_is_mounted(app, initialized_drive):
    d = initialized_drive("Blue-1")
    backend = get_backend(app)
    backend.fsck_calls.clear()
    with drive_manager.mounted(app, d):
        pass
    assert backend.fsck_calls == [], "a cleanly unmounted drive is not checked"
    drive_manager._update_drive(d.id, dirty_since=datetime.utcnow() - timedelta(hours=1))
    with drive_manager.mounted(app, d):
        assert drive_manager._drive_cols(d.id, "dirty_since")["dirty_since"] is not None, "dirty while mounted"
    assert backend.fsck_calls == ["blue-1"]
    assert drive_manager._drive_cols(d.id, "dirty_since")["dirty_since"] is None, "clean after the unmount"
    assert Event.query.filter_by(code="DRIVE_FSCK_CLEAN").count() == 1


def test_check_and_repair_filesystem_action(app, nights, initialized_drive, client):
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    assert sync(app, d).status == "ok"
    for j in Job.query.filter_by(status="queued").all():     # the scrub the sync queued
        jobs.cancel(j.id)
    drive_manager.poll(app)
    backend = get_backend(app)

    # errors e2fsck fixed itself: warning, every night re-checked
    pathlib.Path(os.path.join(sim_dir(app), "fsck_exit")).write_text("1")
    r = client.post(f"/api/drives/{d.id}/fsck", json={})
    assert r.status_code == 202
    job_id = r.get_json()["job"]["id"]
    jobs.run_job_now(app, job_id)
    db.session.expire_all()
    job = db.session.get(Job, job_id)
    assert job.status == "warning" and "repaired errors" in job.summary, job_log(job)
    assert Job.query.filter_by(kind="scrub", drive_id=d.id, status="queued").count() >= 1
    assert Event.query.filter_by(code="DRIVE_FSCK_REPAIRED").count() == 1

    # errors e2fsck cannot fix: the drive is not used until a person repaired it
    pathlib.Path(os.path.join(sim_dir(app), "fsck_exit")).write_text("4")
    job = run_job(app, "fsck", "repair.run_fsck", drive_id=d.id, params={"drive_id": d.id})
    assert job.status == "failed" and "could not fix" in job.summary
    db.session.expire_all()
    assert db.session.get(Drive, d.id).fsck_problem
    ok, msg = kuma.health(app)
    assert not ok and "Blue-1 filesystem needs repair" in msg
    assert "needs a manual repair" in client.get(f"/drives/{d.id}").get_data(as_text=True)
    with pytest.raises(DriveError, match="could not fix"):
        with drive_manager.mounted(app, db.session.get(Drive, d.id)):
            pass
    assert Event.query.filter_by(code="DRIVE_FSCK_FAILED", level="ERROR").count() == 1

    # fixed by hand (see OPERATIONS.md), checked again from the drive page: usable again
    pathlib.Path(os.path.join(sim_dir(app), "fsck_exit")).write_text("0")
    job = run_job(app, "fsck", "repair.run_fsck", drive_id=d.id, params={"drive_id": d.id})
    assert job.status == "ok" and "clean" in job.summary
    db.session.expire_all()
    assert db.session.get(Drive, d.id).fsck_problem is None
    with drive_manager.mounted(app, db.session.get(Drive, d.id)):
        pass
    assert backend.fsck_calls.count("blue-1") >= 3


def test_fsck_is_refused_while_the_drive_is_busy(app, initialized_drive, client):
    d = initialized_drive("Blue-1")
    jobs.submit("scrub", "scrub.run_scrub", drive_id=d.id, params={"drive_id": d.id})
    r = client.post(f"/api/drives/{d.id}/fsck", json={})
    assert r.status_code == 409


def test_interrupted_prune_is_rechecked_and_recopied(app, nights, initialized_drive):
    """A drive pulled while a night was being deleted or written: the repair finds the
    damaged night, marks it corrupt (kept), and the sync copies it again from headset."""
    days = nights.days(2)
    d = initialized_drive("Blue-1")
    assert sync(app, d).status == "ok"
    victim = days[0]
    os.remove(os.path.join(night_dir(app, victim), "wikijs.dump"))       # half-deleted folder
    drive_manager.mark_nights_touched(d.id, [victim], True)
    db.session.expire_all()
    blue = db.session.get(Drive, d.id)
    blue.unsafe_removal_at = datetime.utcnow()
    blue.unsafe_removal_detail = "it was mounted and in use by job #9 (sync)"
    db.session.commit()

    rep = run_job(app, "repair", "repair.run_repair", drive_id=d.id, params={"drive_id": d.id})
    assert rep.status == "warning" and "damaged" in rep.summary, job_log(rep)
    row = DriveNight.query.filter_by(drive_id=d.id, night=victim).one()
    assert row.status == "corrupt" and os.path.isdir(night_dir(app, victim)), "marked and kept"
    db.session.expire_all()
    assert db.session.get(Drive, d.id).unsafe_removal_at is None
    job = sync(app, d, trigger="insert")
    assert job.status == "warning", job_log(job)
    assert DriveNight.query.filter_by(drive_id=d.id, night=victim).one().status == "ok"
    assert os.path.isfile(os.path.join(night_dir(app, victim), "wikijs.dump"))


def test_bad_copy_is_kept_until_its_replacement_is_verified(app, nights, initialized_drive, monkeypatch):
    """C1: the corrupt copy is not deleted first; a failed re-copy leaves it in place."""
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    assert sync(app, d).status == "ok"
    corrupt_file(os.path.join(night_dir(app, TODAY), "wikijs.dump"))
    scrub = run_job(app, "scrub", "scrub.run_scrub", drive_id=d.id, params={"drive_id": d.id, "nights": None})
    assert scrub.status == "failed"
    assert DriveNight.query.filter_by(drive_id=d.id, night=TODAY).one().status == "corrupt"

    monkeypatch.setattr(sync_mod, "_verify_pending", lambda *a, **k: ["simulated: read back wrong"])
    job = sync(app, d)
    assert job.status == "failed"
    assert os.path.isdir(night_dir(app, TODAY)), "the old copy is still there"
    assert Event.query.filter_by(code="NIGHT_REPLACED").count() == 0
    monkeypatch.undo()
    job = sync(app, d)
    assert job.status == "warning" and "replaced 1 bad copy" in job.summary, job_log(job)
    assert DriveNight.query.filter_by(drive_id=d.id, night=TODAY).one().status == "ok"
    assert Event.query.filter_by(code="NIGHT_REPLACED").count() == 1


def test_corrupt_night_no_longer_on_headset_is_kept(app, nights, initialized_drive):
    import shutil
    days = nights.days(2)
    d = initialized_drive("Blue-1")
    assert sync(app, d).status == "ok"
    corrupt_file(os.path.join(night_dir(app, days[0]), "wikijs.dump"))
    shutil.rmtree(os.path.join(app.config["SOURCE_ROOT"], days[0].isoformat()))
    run_job(app, "scrub", "scrub.run_scrub", drive_id=d.id, params={"drive_id": d.id, "nights": None})
    assert DriveNight.query.filter_by(drive_id=d.id, night=days[0]).one().status == "corrupt"
    sync(app, d)
    assert os.path.isdir(night_dir(app, days[0])), "a copy nobody can replace is never deleted by a sync"


def test_night_removed_from_headset_during_copy_is_not_the_drives_fault(app, nights, initialized_drive, monkeypatch):
    """C7: the 12-day rotation deleting a night mid-copy does not pause pruning."""
    import shutil
    from app.services import integrity
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    real = integrity.copy_file

    def rotate(src, dst, *a, **k):
        shutil.rmtree(os.path.dirname(src))
        return real(src, dst, *a, **k)
    monkeypatch.setattr(integrity, "copy_file", rotate)
    job = sync(app, d)
    assert job.status == "failed" and "removed from headset during the copy" in job.summary
    db.session.expire_all()
    assert db.session.get(Drive, d.id).prune_hold is None
