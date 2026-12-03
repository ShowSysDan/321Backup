"""Regression tests for the data-path sweep: sync pruning order, repair marks, a refresh
that overruns the daily sync, the refresh-log cache, manual jobs merged into weaker
queued ones, and the restore guards."""
import os
from datetime import date, datetime, time, timedelta

from app import db
from app.models import Drive, DriveNight, Event, Job
from app.services import jobs, restore, source, watchdog
from app.services import sync as sync_mod
from app.services.sync import plan_sync
from conftest import TODAY, job_log

GB = 10 ** 9


def d(n: int) -> date:
    return date(2026, 11, 30) + timedelta(days=n)


def nights_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key, "fs", "321backup", "nights")


def on_drive(app, key="blue-1"):
    return sorted(os.listdir(nights_dir(app, key)))


def sync(app, drive, trigger="manual"):
    job = jobs.submit("sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id},
                      trigger=trigger, dedupe=False)
    jobs.run_job_now(app, job.id)
    db.session.expire_all()
    return db.session.get(Job, job.id)


# ── plan_sync: bad copies are pruned before good nights ─────────────────

def test_plan_prunes_stale_bad_copy_before_good_nights():
    on = {d(-10): 20 * GB, d(-5): 20 * GB, d(-4): 20 * GB}      # d(-5) is a corrupt copy
    p = plan_sync(100 * GB, 35 * GB, 10, on, {d(0): 30 * GB}, bad={d(-5)})
    assert p.copy == [d(0)] and p.prune == [d(-5)], "the corrupt copy goes, not the oldest good night"
    assert p.prune_for == {d(0): [d(-5)]}


def test_plan_bad_copy_newer_than_backfill_does_not_stop_it():
    on = {d(-1): 20 * GB, d(-3): 20 * GB}                         # d(-1) is bad
    p = plan_sync(100 * GB, 25 * GB, 10, on, {d(-2): 30 * GB}, bad={d(-1)})
    assert p.copy == [d(-2)] and p.prune == [d(-1)]


def test_plan_without_bad_is_unchanged():
    on = {d(-5): 20 * GB, d(-4): 20 * GB, d(-3): 20 * GB}
    p = plan_sync(100 * GB, 50 * GB, 10, on, {d(0): 25 * GB, d(-1): 25 * GB})
    assert p.copy == [d(0), d(-1)] and p.prune == [d(-5)]
    assert p.prune_for == {d(0): [], d(-1): [d(-5)]}


# ── Execution: a night's own bad copy goes before any good night ─────────

def test_failed_replace_keeps_the_only_good_night(app, nights, initialized_drive, monkeypatch):
    pad = 300_000
    a, b, c = TODAY - timedelta(days=4), TODAY - timedelta(days=3), TODAY - timedelta(days=2)
    nights.add(a, pad_bytes=pad)
    drive = initialized_drive("Blue-1", size_bytes=900_000)
    assert sync(app, drive).status == "ok"
    nights.add(c, pad_bytes=pad)
    assert sync(app, drive).status == "ok"
    assert on_drive(app) == [a.isoformat(), c.isoformat()]

    # c's copy goes bad; b appears on headset (older than c).
    row = DriveNight.query.filter_by(drive_id=drive.id, night=c).one()
    row.status = "corrupt"
    db.session.commit()
    nights.add(b, pad_bytes=pad)

    monkeypatch.setattr(sync_mod, "_verify_pending", lambda *a_, **k: ["simulated mismatch"])
    job = sync(app, drive)
    assert job.status == "failed", job_log(job)
    assert a.isoformat() in on_drive(app), "the good night must not be pruned for a copy that failed"
    assert DriveNight.query.filter_by(drive_id=drive.id, night=a, status="ok").count() == 1


# ── A failed copy leaves no repair mark when nothing is left on the drive ─

def test_failed_copy_clears_its_repair_mark(app, nights, initialized_drive, monkeypatch):
    nights.days(1, end=TODAY - timedelta(days=1))
    drive = initialized_drive("Blue-1")
    assert sync(app, drive).status == "ok"
    nights.add(TODAY)

    def boom(*a, **k):
        raise sync_mod._NightError("night rotated away on headset")
    monkeypatch.setattr(sync_mod, "_copy_night", boom)
    job = sync(app, drive, "schedule")
    assert job.status == "failed", job_log(job)
    db.session.expire_all()
    assert db.session.get(Drive, drive.id).repair_night_list == []


# ── Refresh still running at the daily sync ──────────────────────────────

def test_refresh_running_at_daily_sync_queues_a_follow_up(app, nights, initialized_drive, monkeypatch):
    nights.days(1, end=TODAY - timedelta(days=1))
    drive = initialized_drive("Blue-1")
    assert sync(app, drive).status == "ok"
    nights.add(TODAY, status="running")
    monkeypatch.setattr(watchdog, "_now", lambda: datetime.combine(TODAY, time(3, 30)))
    armed = []
    monkeypatch.setattr(sync_mod, "_arm_refresh_wait", lambda app_, did, *a: armed.append(did) or True)
    sync_mod._refresh_waits.clear()
    sync_mod._refresh_waits_day.clear()

    job = sync(app, drive, "schedule")
    assert job.status == "skipped", job_log(job)
    assert armed == [drive.id]
    ev = Event.query.filter_by(code="SYNC_WAITING_FOR_REFRESH").one()
    assert ev.level == "WARNING"

    # Still running at the next check: keep waiting, queue nothing.
    sync_mod.refresh_followup(app, drive.id)
    assert armed == [drive.id, drive.id]
    assert Job.query.filter_by(kind="sync", status="queued").count() == 0

    # The refresh finished: the follow-up queues a sync that copies the night.
    nights.runs[-1] = (TODAY, "done")
    nights.write_log()
    sync_mod.refresh_followup(app, drive.id)
    queued = Job.query.filter_by(kind="sync", status="queued").one()
    assert queued.trigger == "schedule"
    assert drive.id not in sync_mod._refresh_waits
    jobs.run_job_now(app, queued.id)
    assert TODAY.isoformat() in on_drive(app)


def test_refresh_never_finishing_warns_drive_behind(app, nights, initialized_drive, monkeypatch):
    nights.days(1, end=TODAY - timedelta(days=1))
    drive = initialized_drive("Blue-1")
    nights.add(TODAY, status="running")
    monkeypatch.setattr(watchdog, "_now", lambda: datetime.combine(TODAY, time(8, 5)))
    sync_mod._refresh_waits.add(drive.id)
    sync_mod.refresh_followup(app, drive.id)
    assert Event.query.filter_by(code="SYNC_BEHIND").count() == 1
    assert Job.query.filter_by(kind="sync", status="queued").count() == 0
    assert drive.id not in sync_mod._refresh_waits


# ── Refresh log cache ────────────────────────────────────────────────────

def test_refresh_log_parse_is_cached(app, nights, monkeypatch):
    nights.add(TODAY - timedelta(days=1), folder=False)
    calls = []
    real = source._read_log_text
    monkeypatch.setattr(source, "_read_log_text", lambda p: calls.append(p) or real(p))
    path = app.config["REFRESH_LOG"]
    first = source.parse_refresh_log(path)
    assert source.parse_refresh_log(path) == first
    assert calls == [path]
    nights.add(TODAY, status="running", folder=False)
    assert source.parse_refresh_log(path)[TODAY.isoformat()] == "running"
    assert len(calls) == 2


# ── Manual Sync / Scrub never merged into a weaker queued job ────────────

def test_manual_sync_upgrades_queued_scheduled_sync(app, initialized_drive, client):
    drive = initialized_drive("Blue-1")
    sched = jobs.submit("sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id},
                        trigger="schedule")
    r = client.post(f"/api/drives/{drive.id}/sync", json={})
    assert r.status_code == 202
    assert r.get_json()["job"]["id"] == sched.id
    db.session.expire_all()
    assert db.session.get(Job, sched.id).trigger == "manual"
    assert Job.query.filter_by(kind="sync").count() == 1


def test_manual_scrub_becomes_full_scrub(app, initialized_drive, client):
    drive = initialized_drive("Blue-1")
    due = jobs.submit("scrub", "scrub.run_scrub", drive_id=drive.id,
                      params={"drive_id": drive.id, "nights": None, "due_only": True}, trigger="schedule")
    r = client.post(f"/api/drives/{drive.id}/scrub", json={})
    assert r.status_code == 202
    db.session.expire_all()
    job = db.session.get(Job, due.id)
    assert job.trigger == "manual" and not job.params_dict.get("due_only")


def test_manual_sync_behind_running_scheduled_sync_is_queued(app, initialized_drive, client):
    drive = initialized_drive("Blue-1")
    sched = jobs.submit("sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id},
                        trigger="schedule")
    Job.query.filter_by(id=sched.id).update({"status": "running"})
    db.session.commit()
    jobs._current_job_id = sched.id           # it is really running (not a stale row)
    try:
        r = client.post(f"/api/drives/{drive.id}/sync", json={})
    finally:
        jobs._current_job_id = None
    new = r.get_json()["job"]
    assert new["id"] != sched.id and new["status"] == "queued" and new["trigger"] == "manual"


def test_manual_sync_dedupes_into_queued_manual_sync(app, initialized_drive, client):
    drive = initialized_drive("Blue-1")
    first = client.post(f"/api/drives/{drive.id}/sync", json={}).get_json()["job"]["id"]
    second = client.post(f"/api/drives/{drive.id}/sync", json={}).get_json()["job"]["id"]
    assert first == second


# ── Restore guards ───────────────────────────────────────────────────────

def test_leftover_verify_dbs_are_dropped(app, monkeypatch):
    monkeypatch.setattr(restore.pgtools, "run_sql", lambda *a, **k: [
        ("postgres",), ("ProductionDatabase",), ("ProductionDatabase_321verify",),
        ("Gone_321verify",), ("Keep_321verify",)])
    dropped = []
    monkeypatch.setattr(restore, "drop_database", lambda app_, n: dropped.append(n))
    out = restore.drop_leftover_verify_dbs(app, keep=["Keep_321verify"])
    assert out == dropped == ["Gone_321verify", "ProductionDatabase_321verify"]
    assert Event.query.filter_by(code="VERIFY_DB_DROPPED").count() == 2


def test_replace_restore_stops_when_refresh_window_is_reached(app, monkeypatch, tmp_path):
    clock = [datetime.combine(TODAY, time(1, 40))]
    monkeypatch.setattr(restore, "_clock", lambda: clock[0])
    monkeypatch.setattr(restore, "_open_headset_night", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(restore, "dumps_in_dir", lambda p: ["a", "b", "c"])
    restored = []

    def fake_restore(app_, ctx, path, base, target, gstate):
        restored.append(base)
        clock[0] = datetime.combine(TODAY, time(1, 50))     # the first one ran into 01:45
        return {"target": base, "toc": {}, "errors": 0}
    monkeypatch.setattr(restore, "restore_database", fake_restore)
    monkeypatch.setattr(restore, "compare", lambda *a, **k: {
        "missing_tables": [], "tables_restored": 1, "size_restored": 1})
    job = jobs.submit("restore", "restore.run_restore",
                      params={"source": "headset", "night": TODAY.isoformat(), "mode": "replace"})
    jobs.run_job_now(app, job.id)
    db.session.expire_all()
    job = db.session.get(Job, job.id)
    assert restored == ["a"]
    assert job.status == "failed" and "b, c" in job.summary, job_log(job)
