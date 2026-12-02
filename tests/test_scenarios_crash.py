"""Scenario tests C: the service or a script stops at a bad moment. Everything left
behind is cleaned up or reported loudly, a dead worker/scheduler is noticed, a
missed 03:30 run is made up, and a failed or missing 02:00 refresh is reported."""
import os
import threading
from datetime import datetime, time, timedelta


from app import db
from app.models import Drive, Event, Job, set_state
from app.services import drive_manager, jobs, kuma, restore, scheduler, watchdog
from app.services.drives import get_backend
from conftest import TODAY, apply_settings, job_log


def sim_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key)


def test_restart_after_a_crash_mid_sync(app, nights, initialized_drive):
    """Kill -9 during a sync, with the drive mounted and a hold left by a restore."""
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    # What the dead process left: a running sync, a queued scrub, a restore that held the
    # 02:00 refresh, the drive mounted and dirty, an unfinished copy on it.
    sync_job = jobs.submit("sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id}, trigger="schedule")
    scrub_job = jobs.submit("scrub", "scrub.run_scrub", drive_id=d.id, params={"drive_id": d.id})
    hold_job = jobs.submit("restore", "restore.run_restore", params={"source": "headset", "hold": True,
                                                                     "night": TODAY.isoformat()}, dedupe=False)
    sync_job.status = "running"
    hold_job.status = "running"
    db.session.commit()
    restore.set_hold(app, True, f"recovery restore (job {hold_job.id})")
    backend = get_backend(app)
    backend.mount(backend.find("blue-1"))
    drive_manager._update_drive(d.id, dirty_since=datetime.utcnow())
    partial = os.path.join(sim_dir(app), "fs", "321backup", "nights", TODAY.isoformat() + ".partial")
    os.makedirs(partial)
    while not jobs._queue.empty():
        jobs._queue.get_nowait()

    stale = jobs.recover_interrupted(app)
    watchdog.startup_recovery(app, stale)

    db.session.expire_all()
    assert {j.status for j in Job.query.filter(Job.id.in_([sync_job.id, scrub_job.id, hold_job.id]))} == {"failed"}
    ev = {e.code: e for e in Event.query.all()}
    assert ev["JOB_INTERRUPTED"].level in ("ERROR", "WARNING")
    assert Event.query.filter_by(code="JOB_INTERRUPTED", level="ERROR").count() == 2
    assert not os.path.exists(os.path.join(sim_dir(app), ".mounted")), "left-over mount removed"
    assert "DRIVE_UNMOUNTED_AT_START" in ev
    assert ev["HOLD_LEFT_SET"].level == "ERROR", "the hold is never left set silently"
    assert restore.hold_status(app)["on"], "and never cleared behind the operator's back"

    # First poll after the restart: the docked drive counts as inserted, is repaired
    # (dirty → e2fsck -p first; the unfinished copy is removed) and synced.
    drive_manager.poll(app)
    assert Event.query.filter_by(code="DRIVE_FOUND").count() == 1
    queued = Job.query.filter_by(status="queued", drive_id=d.id).order_by(Job.id).all()
    assert [j.kind for j in queued] == ["repair", "sync"]
    backend.fsck_calls.clear()
    jobs.run_job_now(app, queued[0].id)
    db.session.expire_all()
    rep = db.session.get(Job, queued[0].id)
    assert rep.status in ("ok", "warning"), job_log(rep)
    assert backend.fsck_calls == ["blue-1"]
    assert not os.path.exists(partial)
    assert db.session.get(Drive, d.id).dirty_since is None


def test_job_end_that_cannot_be_recorded_is_retried_then_reported(app, monkeypatch):
    """C2: a DB error while finishing a job never leaves a silent 'running' zombie."""
    real = jobs._record_end
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("disk I/O error")
        return real(*a, **k)
    monkeypatch.setattr(jobs, "_record_end", flaky)
    job = jobs.submit("source_check", "source.run_source_check", params={})
    assert jobs.run_job_now(app, job.id) == "ok"
    db.session.expire_all()
    assert db.session.get(Job, job.id).status == "ok", "recorded on the retry"

    monkeypatch.setattr(jobs, "_record_end", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    job2 = jobs.submit("source_check", "source.run_source_check", params={})
    jobs.run_job_now(app, job2.id)
    ok, msg = kuma.health(app)
    assert not ok and "job runner error" in msg
    monkeypatch.setattr(jobs, "_record_end", real)
    # The zombie row does not swallow the next submit: it is closed and a new job queued.
    db.session.expire_all()
    assert db.session.get(Job, job2.id).status == "running"
    job3 = jobs.submit("source_check", "source.run_source_check", params={})
    assert job3.id != job2.id
    db.session.expire_all()
    assert db.session.get(Job, job2.id).status == "failed"
    assert Event.query.filter_by(code="JOB_LOST").count() == 1


def test_hung_job_turns_health_down_and_daily_sync_says_why(app, initialized_drive):
    """C3: a job running for hours is reported, and tonight's sync says it could not queue."""
    d = initialized_drive("Blue-1")
    hung = jobs.submit("sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id}, trigger="insert")
    hung.status = "running"
    hung.started_at = datetime.utcnow() - timedelta(hours=10)
    db.session.commit()
    jobs._current_job_id = hung.id
    try:
        ok, msg = kuma.health(app)
        assert not ok and f"job #{hung.id} running for over 6 h" in msg
        found = watchdog.check_once(app)
        assert any("may be hung" in f for f in found)
        watchdog.check_once(app)
        assert Event.query.filter_by(code="JOB_STUCK").count() == 1, "reported once"
        scheduler.daily_sync(app)
        assert Event.query.filter(Event.code == "DAILY_SYNC", Event.message.contains("still running")).count() == 1
    finally:
        jobs._current_job_id = None


def test_watchdog_restarts_a_dead_worker(app, monkeypatch):
    started = []
    monkeypatch.setattr(jobs, "_worker_loop", lambda app: started.append(True))
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    monkeypatch.setattr(jobs, "_worker", dead)
    assert jobs.runner_error() == "the job worker thread has stopped"
    found = watchdog.check_once(app)
    assert any("worker thread had stopped" in f for f in found)
    jobs._worker.join(2)
    assert started == [True]
    assert Event.query.filter_by(code="WATCHDOG_WORKER_RESTARTED").count() == 1
    monkeypatch.setattr(jobs, "_worker", None)


def test_watchdog_restarts_a_stopped_scheduler(app):
    s = scheduler.init_scheduler(app)
    try:
        s.shutdown(wait=True)
        assert scheduler.problem() == "the scheduler has stopped"
        watchdog.check_once(app)
        assert scheduler.get_scheduler() is not s and scheduler.get_scheduler().running
        assert Event.query.filter_by(code="WATCHDOG_SCHEDULER").count() == 1
    finally:
        cur = scheduler.get_scheduler()
        if cur is not None and cur.running:
            cur.shutdown(wait=True)
        scheduler._scheduler = None


def test_missed_daily_sync_is_made_up_and_reported(app, nights, initialized_drive, monkeypatch):
    """C4: the app was down at 03:30."""
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    noon = datetime.combine(TODAY, time(12, 0))
    monkeypatch.setattr(watchdog, "_now", lambda: noon)
    assert watchdog.daily_sync_missed(app)
    assert watchdog.daily_sync_overdue(app) is None, "never ran: nothing to compare (fresh install)"
    set_state(watchdog.LAST_DAILY_KEY, (datetime.utcnow() - timedelta(days=2)).isoformat())
    ok, msg = kuma.health(app)
    assert not ok and "daily sync has not run since" in msg
    assert watchdog.catch_up_daily(app)
    assert Event.query.filter_by(code="DAILY_SYNC_CATCHUP").count() == 1
    assert Job.query.filter_by(kind="sync", drive_id=d.id, trigger="schedule").count() == 1
    assert not watchdog.daily_sync_missed(app)
    assert not watchdog.catch_up_daily(app), "only once"
    assert watchdog.daily_sync_overdue(app) is None


def test_last_slot_logic(app):
    apply_settings(app, {"DAILY_SYNC_TIME": "03:30"})
    assert watchdog.last_slot(app, datetime(2026, 12, 2, 4, 0)) == datetime(2026, 12, 2, 3, 30)
    assert watchdog.last_slot(app, datetime(2026, 12, 2, 3, 0)) == datetime(2026, 12, 1, 3, 30)


def test_missing_or_failed_refresh_is_reported(app, nights, monkeypatch):
    nights.add(TODAY - timedelta(days=1))
    at = datetime.combine(TODAY, time(9, 0))
    monkeypatch.setattr(watchdog, "_now", lambda: at)
    level, msg = watchdog.refresh_problem(app)
    assert level == "ERROR" and "did not run" in msg
    ok, hmsg = kuma.health(app)
    assert not ok and "today's 02:00 refresh did not run" in hmsg
    scheduler.daily_sync(app)
    assert Event.query.filter_by(code="REFRESH_PROBLEM").one().level == "ERROR"
    # Held on purpose: not a problem.
    restore.set_hold(app, True, "recovery")
    assert watchdog.refresh_problem(app) is None
    restore.set_hold(app, False)
    nights.add(TODAY, status="failed")
    assert "failed" in watchdog.refresh_problem(app)[1]
    # Before 03:15 nothing is expected yet.
    monkeypatch.setattr(watchdog, "_now", lambda: datetime.combine(TODAY, time(2, 30)))
    assert watchdog.refresh_problem(app) is None


def test_old_hold_turns_health_down(app):
    path = app.config["HOLD_FLAG_PATH"]
    since = (datetime.utcnow() - timedelta(hours=30)).replace(microsecond=0).isoformat()
    with open(path, "w") as fh:
        fh.write(f"recovery of last week [since {since}Z]\n")
    ok, msg = kuma.health(app)
    assert not ok and "refresh hold set for 30 h" in msg


def test_future_dated_night_folder_is_ignored(app, nights):
    """C9: a wrong clock at 02:00 must not hide staleness or pin a 'newest' night for ever."""
    from app.services import source
    nights.add(TODAY)
    nights.add(TODAY + timedelta(days=365))
    rows = source.scan(app)
    assert {r.night for r in rows} == {TODAY}
    assert Event.query.filter_by(code="NIGHT_FUTURE").count() == 1
    assert [r.night for r in source.eligible_nights(app)] == [TODAY]
