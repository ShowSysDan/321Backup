"""Bounded tables: the daily trim keeps events and job logs from growing for ever.
Fast (in-memory SQLite); runs in the normal suite."""
from datetime import datetime, timedelta


def test_trim_job_logs_drops_only_old_finished_jobs(app):
    from app import db
    from app.models import Job, JobLog
    from app.services.events import trim_job_logs

    now = datetime.utcnow()
    old = Job(kind="sync", handler="sync.run_sync", status="ok", trigger="schedule",
              created_at=now - timedelta(days=400), finished_at=now - timedelta(days=400))
    recent = Job(kind="sync", handler="sync.run_sync", status="ok", trigger="schedule",
                 created_at=now - timedelta(days=3), finished_at=now - timedelta(days=3))
    running = Job(kind="sync", handler="sync.run_sync", status="running", trigger="schedule",
                  created_at=now - timedelta(days=400))
    db.session.add_all([old, recent, running])
    db.session.commit()
    for j in (old, recent, running):
        db.session.add_all([JobLog(job_id=j.id, level="INFO", message=f"line {i}") for i in range(5)])
    db.session.commit()

    assert trim_job_logs() == 5
    left = {jid for (jid,) in db.session.query(JobLog.job_id).distinct()}
    assert left == {recent.id, running.id}
    assert Job.query.count() == 3                 # the job rows themselves stay


def test_trim_events_keeps_newest(app):
    from app import db
    from app.models import Event
    from app.services.events import trim_events

    db.session.add_all([Event(level="INFO", code="X", message=str(i)) for i in range(30)])
    db.session.commit()
    trim_events(keep=10)
    assert Event.query.count() == 10
    assert sorted(int(e.message) for e in Event.query.all()) == list(range(20, 30))
