"""Regression tests for the job runner / scheduler / watchdog / retention sweep."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta

from app import db
from app.models import Drive, DriveVisit, Event, Job, JobLog
from app.services import drive_manager, jobs, retention, scheduler, usage, watchdog


def _job(**kw):
    kw.setdefault("kind", "sync")
    kw.setdefault("handler", "sync.run_sync")
    kw.setdefault("status", "queued")
    kw.setdefault("params", "{}")
    j = Job(**kw)
    db.session.add(j)
    db.session.commit()
    return j


def _set(job_id, **values):
    Job.query.filter(Job.id == job_id).update(values, synchronize_session=False)
    db.session.commit()


def _write_elsewhere(job_id, **values):
    """Write a row as another thread would: this session's loaded copy stays stale."""
    with db.engine.begin() as conn:
        conn.execute(Job.__table__.update().where(Job.__table__.c.id == job_id).values(**values))


# ── cancel / start race ──────────────────────────────────────────────────

def test_cancel_of_a_job_the_worker_just_started_requests_a_cancel(app):
    j = _job()
    assert db.session.get(Job, j.id).status == "queued"     # the request saw it 'queued'
    _write_elsewhere(j.id, status="running", started_at=datetime.utcnow())
    assert jobs.cancel(j.id)
    db.session.expire_all()
    row = db.session.get(Job, j.id)
    assert row.status == "running" and row.cancel_requested
    assert j.id in jobs._cancel_flags


def test_worker_does_not_start_a_job_cancelled_meanwhile(app, monkeypatch):
    ran = []
    jobs.register_handler("test.noop", lambda ctx: ran.append(1))
    j = _job(handler="test.noop", kind="test")
    real_get = db.session.get

    def get_then_cancel(model, ident, *a, **kw):
        obj = real_get(model, ident, *a, **kw)
        if model is Job and ident == j.id and not ran and obj.status == "queued":
            _write_elsewhere(j.id, status="cancelled")   # cancel() lands between read and start
            monkeypatch.setattr(db.session, "get", real_get)
        return obj
    monkeypatch.setattr(db.session, "get", get_then_cancel)
    assert jobs.run_job_now(app, j.id) == "cancelled"
    assert ran == [] and jobs.current_job_id() is None


# ── finish / submit race ─────────────────────────────────────────────────

def test_current_job_id_is_kept_until_the_end_is_recorded(app, monkeypatch):
    seen = []
    jobs.register_handler("test.noop", lambda ctx: None)
    real = jobs._record_end

    def record(job_id, status, summary):
        seen.append(jobs.current_job_id())
        return real(job_id, status, summary)
    monkeypatch.setattr(jobs, "_record_end", record)
    j = _job(handler="test.noop", kind="test")
    assert jobs.run_job_now(app, j.id) == "ok"
    assert seen == [j.id] and jobs.current_job_id() is None


def test_close_stale_never_overwrites_an_end_committed_meanwhile(app):
    j = _job(status="running", started_at=datetime.utcnow())
    stale = db.session.get(Job, j.id)
    assert stale.status == "running"
    _write_elsewhere(j.id, status="ok", finished_at=datetime.utcnow())   # the worker
    assert jobs._close_stale(stale) is True       # not live: never deduped into
    db.session.expire_all()
    assert db.session.get(Job, j.id).status == "ok"
    assert Event.query.filter_by(code="JOB_LOST").count() == 0


# ── stuck jobs ───────────────────────────────────────────────────────────

def test_long_encrypt_is_not_a_stuck_job_but_a_long_sync_is(app):
    old = datetime.utcnow() - timedelta(hours=10)
    enc = _job(kind="encrypt", handler="drive_keys.run_encrypt", status="running", started_at=old)
    syn = _job(status="running", started_at=old)
    ids = {j.id for j in watchdog.stuck_jobs(app)}
    assert syn.id in ids and enc.id not in ids
    _set(enc.id, started_at=datetime.utcnow() - timedelta(hours=watchdog.LONG_JOB_HOURS + 1))
    msgs = watchdog._stuck_jobs(app)
    enc_msg = [m for m in msgs if f"#{enc.id}" in m][0]
    assert "do not restart" in enc_msg


# ── watchdog events are stored ───────────────────────────────────────────

def test_watchdog_thread_stores_its_events(app, monkeypatch):
    monkeypatch.setattr(jobs, "ensure_worker", lambda a: True)
    monkeypatch.setattr(watchdog, "WATCHDOG_SECONDS", 0.01)
    watchdog._stop.clear()
    t = threading.Thread(target=watchdog._loop, args=(app,), daemon=True)
    t.start()
    try:
        for _ in range(200):
            db.session.expire_all()
            if Event.query.filter_by(code="WATCHDOG_WORKER_RESTARTED").count():
                break
            threading.Event().wait(0.02)
    finally:
        watchdog._stop.set()
        t.join(5)
        watchdog._stop.clear()
    assert Event.query.filter_by(code="WATCHDOG_WORKER_RESTARTED").count() >= 1


# ── scheduler ────────────────────────────────────────────────────────────

def test_a_poll_that_could_not_run_is_not_counted(app, monkeypatch):
    calls = []
    monkeypatch.setattr(drive_manager, "poll", lambda a: calls.append(1))
    monkeypatch.setattr(scheduler, "_last_poll", None)
    with drive_manager._poll_lock:
        scheduler._drive_poll(app)
    assert scheduler._last_poll is None and calls == []
    scheduler._drive_poll(app)
    assert scheduler._last_poll is not None and calls == [1]


def test_restart_keeps_pending_one_shot_jobs(app):
    sched = scheduler.init_scheduler(app)
    try:
        jid = scheduler.schedule_once(app, datetime.utcnow() + timedelta(hours=1), lambda: None)
        new = scheduler.restart(app)
        assert new is not sched
        assert new.get_job(jid) is not None
    finally:
        s = scheduler._scheduler
        scheduler._scheduler = None
        scheduler._last_poll = None
        if s is not None:
            s.shutdown(wait=False)


def test_daily_sync_queues_the_other_drives_when_one_fails(app, initialized_drive, monkeypatch):
    a = initialized_drive("Blue-1")
    b = initialized_drive("Blue-2", key="blue-2")
    for d in (a, b):
        d.present = True
    db.session.commit()
    real = jobs.submit

    def submit(kind, handler, **kw):
        if kw.get("drive_id") == a.id:
            raise RuntimeError("database is locked")
        return real(kind, handler, **kw)
    monkeypatch.setattr(jobs, "submit", submit)
    before = watchdog.last_daily_run()
    scheduler.daily_sync(app)
    assert Job.query.filter_by(kind="sync", drive_id=b.id, trigger="schedule").count() == 1
    ev = Event.query.filter_by(code="DAILY_SYNC", level="ERROR").all()
    assert ev and "Blue-1" in ev[0].message
    assert watchdog.last_daily_run() == before, "not recorded: the catch-up must still see it"


def test_local_tz_prefers_localtime_over_a_stale_etc_timezone(monkeypatch):
    import builtins
    import io
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr(scheduler.os.path, "realpath",
                        lambda p: "/usr/share/zoneinfo/Etc/UTC" if p == "/etc/localtime" else p)
    real_open = builtins.open

    def fake_open(path, *a, **kw):
        if path == "/etc/timezone":
            return io.StringIO("Pacific/Kiritimati\n")
        return real_open(path, *a, **kw)
    monkeypatch.setattr(builtins, "open", fake_open)
    tz = scheduler._local_tz()
    # Never the stale /etc/timezone zone (+14:00, which matches no libc offset here).
    assert str(tz) != "Pacific/Kiritimati"


# ── retries wait for the insert path ─────────────────────────────────────

def test_retry_waits_for_the_repair_after_a_drive_comes_back(app, initialized_drive):
    d = initialized_drive("Blue-1")
    now = datetime.utcnow()
    d.present = True
    d.sync_retry_at = now - timedelta(minutes=5)
    d.sync_retry_count = 1
    d.inserted_at = now - timedelta(seconds=5)
    d.unsafe_removal_at = now - timedelta(minutes=10)
    db.session.commit()
    assert usage.retry_due(app, now=now) == []                       # just inserted
    assert usage.retry_due(app, now=now + timedelta(seconds=12)) == []   # repair about to be queued
    later = now + timedelta(minutes=5)
    rep = _job(kind="repair", handler="repair.run_repair", drive_id=d.id)
    assert usage.retry_due(app, now=later) == []                     # repair queued first
    _set(rep.id, status="ok", finished_at=later)
    queued = usage.retry_due(app, now=later)
    assert len(queued) == 1
    db.session.expire_all()
    assert db.session.get(Drive, d.id).sync_retry_at is None


def test_retry_is_not_held_for_ever_by_a_failed_repair(app, initialized_drive):
    d = initialized_drive("Blue-1")
    now = datetime.utcnow()
    d.present = True
    d.sync_retry_at = now - timedelta(minutes=5)
    d.inserted_at = now - timedelta(minutes=30)
    d.unsafe_removal_at = now - timedelta(minutes=40)          # its repair failed; flag stays
    db.session.commit()
    assert len(usage.retry_due(app, now=now)) == 1


def test_no_retry_before_the_start_up_scan(app, initialized_drive, monkeypatch):
    d = initialized_drive("Blue-1")
    now = datetime.utcnow()
    d.present = True
    d.sync_retry_at = now - timedelta(minutes=5)
    db.session.commit()
    monkeypatch.setattr(drive_manager, "_startup_scan", True)
    assert usage.retry_due(app, now=now) == []
    monkeypatch.setattr(drive_manager, "_startup_scan", False)
    monkeypatch.setattr(drive_manager, "_startup_recovering", True)
    assert usage.retry_due(app, now=now) == []


def test_a_failed_retry_submit_keeps_the_retry_due(app, initialized_drive, monkeypatch):
    d = initialized_drive("Blue-1")
    now = datetime.utcnow() + timedelta(minutes=5)
    d.present = True
    d.sync_retry_at = now - timedelta(minutes=1)
    db.session.commit()

    def boom(*a, **kw):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(jobs, "submit", boom)
    assert usage.retry_due(app, now=now) == []
    db.session.expire_all()
    assert db.session.get(Drive, d.id).sync_retry_at is not None


# ── retention ────────────────────────────────────────────────────────────

def test_retention_prunes_old_jobs_but_keeps_the_newest_and_restores(app, initialized_drive):
    d = initialized_drive("Blue-1")
    old = datetime.utcnow() - timedelta(days=retention.JOB_KEEP_DAYS + 10)
    old_ok = [_job(drive_id=d.id, status="ok", created_at=old, finished_at=old) for _ in range(3)]
    db.session.add(JobLog(job_id=old_ok[0].id, message="x"))
    db.session.commit()
    restore = _job(kind="restore", handler="restore.run_restore", drive_id=d.id, status="ok",
                   created_at=old, finished_at=old)
    restore2 = _job(kind="restore", handler="restore.run_restore", drive_id=d.id, status="ok",
                    created_at=old, finished_at=old)
    recent = _job(drive_id=d.id, status="failed", finished_at=datetime.utcnow())
    running = _job(drive_id=d.id, status="running", started_at=old, created_at=old)
    o0, o1, o2 = (j.id for j in old_ok)
    keep = {restore.id, restore2.id, recent.id, running.id}
    n = retention.prune_jobs()
    assert n == 2
    left = {j.id for j in Job.query.all()}
    assert o2 in left, "newest of its (drive, kind, status) is kept"
    assert o0 not in left and o1 not in left
    assert keep <= left
    assert JobLog.query.filter_by(job_id=o0).count() == 0


def test_retention_prunes_old_visits_keeping_the_newest(app, initialized_drive, monkeypatch):
    monkeypatch.setattr(retention, "VISIT_KEEP_MIN", 3)
    d = initialized_drive("Blue-1")
    DriveVisit.query.delete()
    old = datetime.utcnow() - timedelta(days=retention.VISIT_KEEP_DAYS + 5)
    for i in range(6):
        db.session.add(DriveVisit(drive_id=d.id, inserted_at=old, removed_at=old))
    db.session.add(DriveVisit(drive_id=d.id, inserted_at=old))       # still open
    db.session.commit()
    assert retention.prune_visits(keep_min=3) == 4
    assert DriveVisit.query.filter_by(drive_id=d.id).count() == 3


def test_job_drive_index_exists(app):
    from sqlalchemy import inspect
    names = {i["name"] for i in inspect(db.engine).get_indexes("jobs")}
    assert "ix_jobs_drive_id" in names
