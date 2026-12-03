"""Drive usage: presence history (in/out of the dock), long-absence warnings, the per-drive
track record, and automatic retries of syncs that ended partial or failed."""
import errno
import json
import os
from datetime import datetime, timedelta

from app import db
from app.models import Drive, DriveVisit, Event, Job
from app.services import alerts, drive_manager, integrity, jobs, usage
from conftest import TODAY, apply_settings, job_log


def sim_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key)


def pull(app, key="blue-1"):
    os.rename(sim_dir(app, key), sim_dir(app, "." + key + "-pulled"))
    drive_manager.poll(app)


def reinsert(app, key="blue-1"):
    os.rename(sim_dir(app, "." + key + "-pulled"), sim_dir(app, key))
    drive_manager.poll(app)


def sync(app, drive, trigger="manual"):
    job = jobs.submit("sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id},
                      trigger=trigger, dedupe=False)
    jobs.run_job_now(app, job.id)
    db.session.expire_all()
    return db.session.get(Job, job.id)


def test_human_duration():
    assert usage.human_duration(3 * 86400 + 6 * 3600 + 120) == "3 days 6 hours"
    assert usage.human_duration(86400 + 60) == "1 day"
    assert usage.human_duration(2 * 3600 + 5 * 60) == "2 hours 5 minutes"
    assert usage.human_duration(30) == "less than a minute"
    assert usage.human_duration(None) == "—"
    assert usage.human_duration(3 * 86400 + 6 * 3600, 1) == "3 days"


def test_presence_history_records_time_away_and_in_dock(app, initialized_drive):
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    assert DriveVisit.query.filter_by(drive_id=d.id, removed_at=None).count() == 1

    pull(app)
    db.session.expire_all()
    d = db.session.get(Drive, d.id)
    assert d.present is False and d.removed_at is not None
    v = DriveVisit.query.filter_by(drive_id=d.id).one()
    assert v.removed_at is not None and v.removal == "safe"
    assert "in the dock" in Event.query.filter_by(code="DRIVE_REMOVED").one().message

    # Pretend it spent 3 days 6 hours offsite.
    gone = datetime.utcnow() - timedelta(days=3, hours=6, minutes=1)
    d.removed_at = gone
    v.removed_at = gone
    db.session.commit()
    reinsert(app)
    ev = Event.query.filter_by(code="DRIVE_INSERTED").one()
    assert "after 3 days 6 hours away" in ev.message and "away_s=" in ev.message
    visits = DriveVisit.query.filter_by(drive_id=d.id).order_by(DriveVisit.id).all()
    assert len(visits) == 2 and visits[1].removed_at is None
    assert 3 * 86400 + 6 * 3600 <= visits[1].away_before_s < 3 * 86400 + 7 * 3600

    rec = usage.drive_record(db.session.get(Drive, d.id))
    assert rec["visits"] == 2 and rec["trips"] == 1 and rec["in_dock_since"]
    hist = usage.visit_history(d.id)
    assert hist[0]["away_before_s"] == visits[1].away_before_s


def test_long_absence_warns_once(app, client, initialized_drive):
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    pull(app)
    db.session.expire_all()
    d = db.session.get(Drive, d.id)
    assert usage.check_away(app) == 0
    d.removed_at = datetime.utcnow() - timedelta(days=20)
    db.session.commit()
    assert usage.check_away(app) == 1
    assert usage.check_away(app) == 0, "once per absence"
    ev = Event.query.filter_by(code="DRIVE_AWAY_LONG").one()
    assert ev.level == "WARNING" and "20 days" in ev.message
    assert any("Blue-1 away" in a.short and not a.down for a in alerts.collect(app))
    page = client.get("/drives").get_data(as_text=True)
    assert "not seen in a while" in page and "out 20 days" in page

    apply_settings(app, {"DRIVE_AWAY_WARN_DAYS": "0"})
    app.config["DRIVE_AWAY_WARN_DAYS"] = 0
    assert not usage.long_away(app, db.session.get(Drive, d.id))


def _fail_first_copy(monkeypatch, times=1):
    real = integrity.copy_file
    left = {"n": times}

    def flaky(*a, **k):
        if left["n"] > 0:
            left["n"] -= 1
            raise OSError(errno.EIO, "Input/output error")
        return real(*a, **k)
    monkeypatch.setattr(integrity, "copy_file", flaky)


def test_failed_sync_is_retried_until_it_catches_up(app, nights, initialized_drive, monkeypatch):
    nights.days(2, end=TODAY)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    _fail_first_copy(monkeypatch)
    job = sync(app, d, trigger="schedule")
    assert job.status == "failed", job_log(job)
    d = db.session.get(Drive, d.id)
    assert d.last_sync_status in ("partial", "failed")
    assert d.sync_retry_count == 1 and d.sync_retry_at is not None
    assert "Input/output error" in d.sync_retry_reason
    ev = Event.query.filter_by(code="SYNC_RETRY_SCHEDULED").one()
    assert ev.level == "WARNING" and "retry 1/10 in 2 min" in ev.message

    # Not due yet: nothing is queued.
    assert usage.retry_due(app) == []
    queued = usage.retry_due(app, now=datetime.utcnow() + timedelta(minutes=3))
    assert len(queued) == 1
    retry = db.session.get(Job, queued[0])
    assert retry.trigger == "retry"
    jobs.run_job_now(app, retry.id)
    db.session.expire_all()
    retry = db.session.get(Job, retry.id)
    assert retry.status in ("ok", "warning"), job_log(retry)
    assert "automatic retry 1" in job_log(retry)
    d = db.session.get(Drive, d.id)
    assert d.last_sync_status == "ok" and d.sync_retry_count == 0 and d.sync_retry_at is None
    assert Event.query.filter_by(code="SYNC_RECOVERED").count() == 1
    assert d.to_dict()["night_count"] == 2


def test_retries_back_off_and_give_up(app, nights, initialized_drive, monkeypatch, client):
    apply_settings(app, {"SYNC_RETRY_MAX": "2"})
    app.config["SYNC_RETRY_MAX"] = 2
    assert [usage.retry_delay_minutes(app, n) for n in (1, 2, 3, 6, 9)] == [2, 4, 8, 60, 60]
    nights.days(1, end=TODAY)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    _fail_first_copy(monkeypatch, times=10)
    sync(app, d, trigger="schedule")
    for n in (1, 2):
        db.session.expire_all()
        assert db.session.get(Drive, d.id).sync_retry_count == n
        jid = usage.retry_due(app, now=datetime.utcnow() + timedelta(hours=2))[0]
        jobs.run_job_now(app, jid)
    db.session.expire_all()
    d = db.session.get(Drive, d.id)
    assert d.sync_retry_at is None and d.sync_retry_count == 2
    gave_up = Event.query.filter_by(code="SYNC_RETRY_GAVE_UP").one()
    assert gave_up.level == "ERROR"
    assert any("retries used up" in a.short for a in alerts.collect(app))
    assert "retries stopped after 2" in client.get(f"/drives/{d.id}").get_data(as_text=True)

    # A manual sync starts a new streak.
    monkeypatch.undo()
    job = sync(app, d, trigger="manual")
    assert job.status in ("ok", "warning"), job_log(job)
    db.session.expire_all()
    assert db.session.get(Drive, d.id).sync_retry_count == 0


def test_no_retry_when_disabled_or_cancelled(app, nights, initialized_drive, monkeypatch):
    apply_settings(app, {"SYNC_RETRY_ENABLED": "false"})
    app.config["SYNC_RETRY_ENABLED"] = False
    nights.days(1, end=TODAY)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    _fail_first_copy(monkeypatch)
    sync(app, d, trigger="schedule")
    db.session.expire_all()
    assert db.session.get(Drive, d.id).sync_retry_at is None
    assert Event.query.filter_by(code="SYNC_RETRY_SCHEDULED").count() == 0

    usage.after_sync(app, d.id, None, retryable=True)
    assert db.session.get(Drive, d.id).sync_retry_at is None


def test_track_record_counts_tests_drills_real_recoveries_and_failures(app, client, initialized_drive):
    d = initialized_drive("Blue-1")
    now = datetime.utcnow()

    def add(kind, status, params=None):
        db.session.add(Job(kind=kind, handler="x", drive_id=d.id, status=status, trigger="manual",
                           params=json.dumps(params or {}), created_at=now, finished_at=now,
                           summary=f"{kind} {status}"))
    add("verify_restore", "ok")
    add("verify_restore", "failed")
    add("restore", "ok", {"mode": "suffix"})
    add("restore", "ok", {"mode": "replace"})
    add("sync", "ok")
    add("sync", "failed")
    db.session.commit()
    rec = usage.drive_record(db.session.get(Drive, d.id))
    assert rec["recovery"]["test"] == {**rec["recovery"]["test"], "ok": 1, "failed": 1}
    assert rec["recovery"]["drill"]["ok"] == 1 and rec["recovery"]["real"]["ok"] == 1
    assert rec["recovered_ok"] and rec["syncs"]["failed"] == 1
    assert rec["failed_jobs"] == 2 and rec["failed_jobs_30d"] == 2
    assert {f["kind"] for f in rec["recent_failures"]} == {"verify_restore", "sync"}

    page = client.get(f"/drives/{d.id}").get_data(as_text=True)
    assert "Track record" in page and "recovered ×1" in page and "In and out of the dock" in page
    assert "recovered ×1" in client.get("/drives").get_data(as_text=True)
    h = client.get(f"/api/drives/{d.id}/history").get_json()
    assert h["record"]["recovery"]["real"]["ok"] == 1 and isinstance(h["visits"], list)
