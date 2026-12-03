"""Regression tests for the second round of sweep fixes (reviewer follow-ups)."""
import dataclasses
import time

import pytest

from app import db
from app.models import Drive, Event, Job
from app.services import drive_keys, drive_manager, kuma, scheduler, watchdog
from app.services import jobs
from app.services import sync as sync_mod
from app.services.drives import get_backend
from app.services.drives.base import DriveBusyError
from test_sweep_keys import _busy_keystore, run_queued, setup_keys


# ── Reseat detected even when the failing job released the dead mount first ──

def test_reseat_after_release_is_an_unsafe_removal(app, initialized_drive):
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    with drive_manager.mounted(app, d):
        rec = drive_manager._mounted[d.id]
        rec.dev = dataclasses.replace(rec.dev, dev_path="/dev/sdb")   # mounted under the dead name
    assert drive_manager._released_dead.get(d.id) == "/dev/sdb"
    drive_manager.poll(app)
    db.session.expire_all()
    row = db.session.get(Drive, d.id)
    assert row.unsafe_removal_at is not None and "pulled and put back" in row.unsafe_removal_detail
    assert Event.query.filter_by(code="DRIVE_REMOVED_UNSAFELY").count() == 1
    assert d.id not in drive_manager._released_dead
    drive_manager.poll(app)
    assert Event.query.filter_by(code="DRIVE_REMOVED_UNSAFELY").count() == 1


def test_mount_alive_is_false_for_a_dead_mount(app, initialized_drive):
    d = initialized_drive("Blue-1")
    with drive_manager.mounted(app, d):
        assert drive_manager.mount_alive(app, d.id)
        rec = drive_manager._mounted[d.id]
        live = rec.dev
        rec.dev = dataclasses.replace(live, dev_path="/dev/sdb")
        try:
            assert not drive_manager.mount_alive(app, d.id)
        finally:
            rec.dev = live
    assert not drive_manager.mount_alive(app, d.id)


# ── A busy helper is not cached as "cannot read" ─────────────────────────

def test_busy_probe_is_not_cached(app, initialized_drive, monkeypatch):
    initialized_drive("Blue-1")
    backend = get_backend(app)
    dev = next(x for x in backend.list_devices() if x.key == "blue-1")

    def busy(_dev):
        raise DriveBusyError("another drive operation holds the lock")
    monkeypatch.setattr(backend, "probe_marker", busy)
    drive_manager._probe_cache.clear()
    with drive_manager._lock:
        marker, detail = drive_manager._probe(backend, dev)
    assert marker is None and detail == drive_manager._PROBE_BUSY
    assert drive_manager._probe_key(dev) not in drive_manager._probe_cache


# ── Watchdog: the poll-stall throttle never hides a stopped scheduler ────

def _watchdog_env(monkeypatch, problem):
    restarts = []
    monkeypatch.setattr(jobs, "ensure_worker", lambda a: False)
    monkeypatch.setattr(scheduler, "problem", lambda: problem)
    monkeypatch.setattr(scheduler, "poll_stalled", lambda: True)
    monkeypatch.setattr(scheduler, "restart", lambda a: restarts.append(1))
    monkeypatch.setattr(kuma, "push", lambda *a, **k: None)
    monkeypatch.setattr(watchdog, "_sched_acted_at", time.monotonic())
    return restarts


def test_stopped_scheduler_restarts_even_right_after_a_poll_stall_restart(app, monkeypatch):
    restarts = _watchdog_env(monkeypatch, "the scheduler has stopped")
    watchdog.check_once(app)
    assert restarts == [1]


def test_poll_stall_restart_is_throttled(app, monkeypatch):
    restarts = _watchdog_env(monkeypatch, f"{scheduler.POLL_STALL_PROBLEM} for 900 s")
    found = watchdog.check_once(app)
    assert restarts == [] and any(scheduler.POLL_STALL_PROBLEM in f for f in found)


def test_scheduler_skips_the_poll_during_start_up_recovery(app, monkeypatch):
    calls = []
    monkeypatch.setattr(drive_manager, "poll", lambda a: calls.append(1))
    monkeypatch.setattr(drive_manager, "_startup_recovering", True)
    scheduler._drive_poll(app)
    assert calls == []


# ── Keys ─────────────────────────────────────────────────────────────────

def test_key_check_with_a_busy_key_store_is_skipped_not_a_drive_problem(app, client, initialized_drive,
                                                                         monkeypatch):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    assert db.session.get(Drive, d.id).encrypted
    _busy_keystore(monkeypatch, app)
    jobs.submit("keys", "drive_keys.run_key_sync", drive_id=d.id, params={"drive_id": d.id})
    (job,) = run_queued(app)
    assert job.status == "skipped", job.status
    assert not db.session.get(Drive, d.id).crypt_error
    assert Event.query.filter_by(code="DRIVE_KEYS_PROBLEM").count() == 0


def test_cancel_refused_when_the_recovery_passphrase_does_not_open_it(app, client, initialized_drive,
                                                                     monkeypatch):
    """A re-key that finished on disk but never got its recovery slot back looks 'not
    started' in the dump: it must not be cancelled (that would offer it to take)."""
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    row = db.session.get(Drive, d.id)
    row.crypt_pending = drive_keys.REKEY
    db.session.commit()
    backend = get_backend(app)
    real = backend.luks_test
    monkeypatch.setattr(backend, "luks_test",
                        lambda dev, secret, *a, **k: None if secret == "recovery" else real(dev, secret, *a, **k))
    r = client.post(f"/api/drives/{d.id}/encrypt/cancel", json={})
    assert r.status_code == 409
    assert db.session.get(Drive, d.id).crypt_pending == drive_keys.REKEY
    monkeypatch.setattr(backend, "luks_test", real)
    r = client.post(f"/api/drives/{d.id}/encrypt/cancel", json={})
    assert r.status_code == 200, r.get_json()
    db.session.expire_all()
    assert db.session.get(Drive, d.id).crypt_pending is None


def test_reinitialize_clears_the_old_rows_crypt_state(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    row = db.session.get(Drive, d.id)
    row.crypt_pending = drive_keys.REKEY
    row.crypt_error = "boom"
    db.session.commit()
    from conftest import run_job
    job = run_job(app, "initialize", "drive_manager.run_initialize",
                  params={"device_key": "blue-1", "name": "Blue-2", "notes": "", "force": True})
    assert job.status in ("ok", "warning"), job.status
    db.session.expire_all()
    old = db.session.get(Drive, d.id)
    assert old.fs_uuid is None and old.crypt_pending is None and old.crypt_error is None
    assert not old.encrypted


# ── Refresh follow-up never stays armed after an error ───────────────────

def test_refresh_followup_error_disarms_the_wait(app, monkeypatch):
    sync_mod._refresh_waits.add(7)

    def boom(app_, drive_id):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(sync_mod, "_refresh_followup", boom)
    with pytest.raises(RuntimeError):
        sync_mod.refresh_followup(app, 7)
    assert 7 not in sync_mod._refresh_waits


def test_refresh_wait_from_an_earlier_day_does_not_block(app, monkeypatch):
    armed = []
    monkeypatch.setattr(sync_mod, "_arm_refresh_wait", lambda app_, did, *a: armed.append(did) or True)
    sync_mod._refresh_waits.clear()
    sync_mod._refresh_waits_day.clear()
    sync_mod._refresh_waits.add(3)
    sync_mod._refresh_waits_day[3] = "2000-01-01"            # its one-shot was lost
    sync_mod.wait_for_refresh(app, 3, "Blue-3", "2000-01-02")
    assert armed == [3]
    sync_mod.wait_for_refresh(app, 3, "Blue-3", "2000-01-02")
    assert armed == [3]


# ── Guard: the trusted set only grows ────────────────────────────────────

def test_guard_keeps_names_through_a_dns_hiccup(app, monkeypatch):
    from app.routes import guard
    app.config["TRUSTED_HOSTS"] = ""
    monkeypatch.setattr(guard, "_local_addresses", lambda: {"localhost", "headset.lan", "10.1.1.1"})
    t = guard._Trusted(guard._configured_hosts(app))
    monkeypatch.setattr(guard, "_local_addresses", lambda: {"localhost"})
    monkeypatch.setattr(guard, "LOCAL_REFRESH_SECONDS", 0)
    assert "unknown.example" not in t                       # triggers the refresh
    assert "headset.lan" in t and "10.1.1.1" in t


# ── Alerts: no restart advice for a long encryption job ──────────────────

def test_stuck_encrypt_alert_never_suggests_a_restart(app, initialized_drive):
    from datetime import datetime, timedelta

    from app.services import alerts
    d = initialized_drive("Blue-1")
    j = Job(kind="encrypt", handler="drive_keys.run_encrypt", drive_id=d.id, status="running",
            trigger="manual", started_at=datetime.utcnow() - timedelta(hours=watchdog.LONG_JOB_HOURS + 1))
    db.session.add(j)
    db.session.commit()
    texts = [a.detail if hasattr(a, "detail") else str(a) for a in alerts.collect(app)]
    hit = [t for t in texts if f"job #{j.id}" in t or "encrypt job" in t]
    assert hit and all("restart 321backup." not in t and "do not restart" in t for t in hit)
