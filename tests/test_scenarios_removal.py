"""Scenario tests B: a drive removed too early is reported loudly (job summary, syslog
events, dashboard banner, Kuma) and repaired automatically when it comes back."""
import errno
import os
from datetime import timedelta

from app import db
from app.models import Drive, DriveNight, Event, Job
from app.services import drive_manager, integrity, jobs, kuma
from app.services.drives import get_backend
from conftest import TODAY, job_log, run_job


def sim_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key)


def pull(app, key="blue-1"):
    os.rename(sim_dir(app, key), sim_dir(app, "." + key + "-pulled"))


def reinsert(app, key="blue-1"):
    os.rename(sim_dir(app, "." + key + "-pulled"), sim_dir(app, key))


def nights_on(app, key="blue-1"):
    return sorted(os.listdir(os.path.join(sim_dir(app, key), "fs", "321backup", "nights")))


def sync(app, drive, trigger="manual"):
    job = jobs.submit("sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id},
                      trigger=trigger, dedupe=False)
    jobs.run_job_now(app, job.id)
    db.session.expire_all()
    return db.session.get(Job, job.id)


def test_drive_pulled_during_copy_end_to_end(app, nights, initialized_drive, client, monkeypatch):
    nights.days(2, end=TODAY - timedelta(days=1))
    d = initialized_drive("Blue-1")
    assert sync(app, d).status == "ok"
    nights.add(TODAY)

    real_copy = integrity.copy_file

    def yank(src, dst, *a, **k):
        pull(app)                         # someone grabs the SSD half way through the copy
        drive_manager.poll(app)           # the dock poll notices while the job still runs
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(integrity, "copy_file", yank)
    job = sync(app, d, trigger="insert")
    monkeypatch.setattr(integrity, "copy_file", real_copy)

    assert job.status == "failed"
    assert "removed from the dock during the copy" in job.summary
    assert f"{TODAY.isoformat()} on Blue-1 is incomplete" in job.summary
    assert "Put Blue-1 back in the dock to repair it" in job.summary
    db.session.expire_all()
    blue = db.session.get(Drive, d.id)
    assert blue.prune_hold is None, "a pulled drive is not a faulty drive"
    assert blue.unsafe_removal_at is not None and "in use by job" in blue.unsafe_removal_detail
    assert blue.dirty_since is not None, "not cleanly unmounted"
    assert TODAY.isoformat() in blue.repair_night_list
    ev = Event.query.filter_by(code="DRIVE_REMOVED_UNSAFELY").one()
    assert ev.level == "ERROR"
    assert Event.query.filter_by(code="DRIVE_REMOVED_DURING_JOB").count() == 1

    # Visible everywhere while it is out.
    ok, msg = kuma.health(app)
    assert not ok and "Blue-1 removed too early" in msg
    page = client.get("/").get_data(as_text=True)
    assert "was removed while it was not safe to remove" in page
    assert "removed too early" in client.get("/drives").get_data(as_text=True)
    status = client.get("/api/status").get_json()
    assert any("Blue-1" in a["message"] and a["level"] == "danger" for a in status["alerts"])

    # Back in the dock: a repair runs first (filesystem check, unfinished copy removed,
    # nights re-checked), then the sync copies the missing night.
    reinsert(app)
    drive_manager.poll(app)
    queued = Job.query.filter_by(status="queued", trigger="insert").order_by(Job.id).all()
    assert [j.kind for j in queued] == ["repair", "sync"]
    backend = get_backend(app)
    backend.fsck_calls.clear()
    jobs.run_job_now(app, queued[0].id)
    db.session.expire_all()
    repair = db.session.get(Job, queued[0].id)
    assert repair.status in ("ok", "warning"), job_log(repair)
    assert backend.fsck_calls == ["blue-1"], "e2fsck -p ran before the read-write mount"
    assert "removed unfinished copy" in job_log(repair)
    blue = db.session.get(Drive, d.id)
    assert blue.unsafe_removal_at is None and blue.repair_nights is None and blue.dirty_since is None
    jobs.run_job_now(app, queued[1].id)
    db.session.expire_all()
    assert db.session.get(Job, queued[1].id).status == "ok"
    assert TODAY.isoformat() in nights_on(app)
    ok, msg = kuma.health(app)
    assert ok, msg
    assert client.get("/api/status").get_json()["alerts"] == []


def test_removed_while_a_job_was_waiting_for_it(app, initialized_drive):
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    jobs.submit("scrub", "scrub.run_scrub", drive_id=d.id, params={"drive_id": d.id}, trigger="manual")
    pull(app)
    drive_manager.poll(app)
    db.session.expire_all()
    blue = db.session.get(Drive, d.id)
    assert blue.unsafe_removal_at is not None and "waiting" in blue.unsafe_removal_detail
    assert Event.query.filter_by(code="DRIVE_REMOVED_UNSAFELY").count() == 1


def test_removal_when_safe_is_quiet(app, initialized_drive, client):
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    assert drive_manager.safe_to_remove(db.session.get(Drive, d.id))
    pull(app)
    drive_manager.poll(app)
    db.session.expire_all()
    assert db.session.get(Drive, d.id).unsafe_removal_at is None
    assert Event.query.filter_by(code="DRIVE_REMOVED").one().level == "INFO"
    assert Event.query.filter_by(code="DRIVE_REMOVED_UNSAFELY").count() == 0
    assert "not safe to remove" not in client.get("/").get_data(as_text=True)


def test_reinsert_during_running_sync_queues_a_fresh_sync(app, initialized_drive):
    """C5: a USB flap during a sync must not lose the re-sync (only a queued sync absorbs it)."""
    d = initialized_drive("Blue-1")
    running = jobs.submit("sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id}, trigger="insert")
    running.status = "running"
    db.session.commit()
    jobs._current_job_id = running.id
    try:
        drive_manager._insert_sync(app, d.id)
    finally:
        jobs._current_job_id = None
    syncs = Job.query.filter_by(kind="sync", drive_id=d.id).order_by(Job.id).all()
    assert [j.status for j in syncs] == ["running", "queued"]


def test_failed_insert_sync_turns_health_down(app, nights, initialized_drive):
    """C5: any failed sync of a drive counts until a later good one, not only scheduled ones."""
    nights.add(TODAY, pad_bytes=900_000)
    d = initialized_drive("Tiny", size_bytes=400_000)
    job = sync(app, d, trigger="insert")
    assert job.status == "failed"
    ok, msg = kuma.health(app)
    assert not ok and "last sync failed (Tiny)" in msg


def test_scrub_does_not_mark_nights_corrupt_when_the_drive_is_pulled(app, nights, initialized_drive, monkeypatch):
    """C1: an I/O error is not corruption; the night stays ok and nothing is deleted."""
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    assert sync(app, d).status == "ok"

    def eio(*a, **k):
        raise OSError(errno.EIO, "Input/output error")
    monkeypatch.setattr(integrity, "sha256_file", eio)
    job = run_job(app, "scrub", "scrub.run_scrub", drive_id=d.id, params={"drive_id": d.id, "nights": None})
    assert job.status == "failed" and "could not be read" in job.summary and "No night was marked bad" in job.summary
    row = DriveNight.query.filter_by(drive_id=d.id, night=TODAY).one()
    assert row.status == "ok"
