"""Regression tests for drive-manager / events sweep fixes."""
import dataclasses
import os
import time

import pytest

from app import db
from app.models import Drive, Event
from app.services import drive_manager, events


def _sim_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key)


# ── A late release never touches a newer mount record ────────────────────

def test_late_release_of_forgotten_mount_leaves_new_mount_alone(app, initialized_drive):
    d = initialized_drive("Blue-1")
    pulled = os.path.join(app.config["SIM_DRIVE_ROOT"], ".pulled")
    req = drive_manager.mounted(app, d, holder="request")
    req.__enter__()
    try:
        os.rename(_sim_dir(app), pulled)                 # pulled while the explorer reads it
        assert drive_manager.forget_unmounted_stale(app) == [d.id]
        os.rename(pulled, _sim_dir(app))                 # put back
        with drive_manager.mounted(app, d, holder="job") as path:
            job_rec = drive_manager._mounted[d.id]
            req.__exit__(None, None, None)               # the stale request finally ends
            req = None
            assert drive_manager._mounted.get(d.id) is job_rec
            assert job_rec.refcount == 1 and job_rec.holders == {"job": 1}
            assert os.path.isdir(path)
            assert os.path.exists(os.path.join(_sim_dir(app), ".mounted")) or job_rec.ready
            drive_manager.remount(app, d)                # still "mounted by this job"
        assert not drive_manager.is_mounted(d)
    finally:
        if req is not None:
            req.__exit__(None, None, None)


# ── Reseat under a mount is not a clean unmount ──────────────────────────

def test_still_listed_requires_same_device_name(app, initialized_drive):
    initialized_drive("Blue-1")
    backend = drive_manager.get_backend(app)
    dev = next(x for x in backend.list_devices() if x.key == "blue-1")
    assert drive_manager._still_listed(backend, dev)
    assert not drive_manager._still_listed(backend, dataclasses.replace(dev, dev_path="/dev/sdb"))


def test_poll_flags_a_drive_reseated_while_mounted(app, initialized_drive):
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    with drive_manager.mounted(app, d):
        rec = drive_manager._mounted[d.id]
        live = rec.dev
        rec.dev = dataclasses.replace(live, dev_path="/dev/sdb")   # mounted under the old name
        try:
            drive_manager.poll(app)
            drive_manager.poll(app)                                # reported once
        finally:
            rec.dev = live
    db.session.expire_all()
    row = db.session.get(Drive, d.id)
    assert row.unsafe_removal_at is not None
    assert "pulled and put back" in row.unsafe_removal_detail
    assert Event.query.filter_by(code="DRIVE_REMOVED_UNSAFELY").count() == 1


# ── Start-up scan survives a failed first poll ───────────────────────────

def test_startup_scan_kept_when_first_poll_fails(app, initialized_drive, monkeypatch):
    initialized_drive("Blue-1")
    drive_manager.poll(app)
    drive_manager.mark_startup()
    real_commit = db.session.commit
    calls = {"n": 0}

    def failing_commit():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database is locked")
        return real_commit()

    monkeypatch.setattr(db.session, "commit", failing_commit)
    drive_manager.poll(app)
    assert drive_manager._startup_scan is True
    monkeypatch.undo()
    drive_manager.poll(app)
    assert drive_manager._startup_scan is False
    assert Event.query.filter_by(code="DRIVE_FOUND").count() == 1


# ── event() while the caller holds the SQLite write lock ─────────────────

def test_event_inside_flushed_transaction_is_deferred_to_commit(app):
    db.session.add(Event(level="INFO", code="CALLER_ROW", message="x"))
    db.session.flush()
    events.event("WARNING", "DEFERRED_ONE", "hello")
    assert db.session.info.get(events._DEFERRED)
    db.session.commit()
    assert not db.session.info.get(events._DEFERRED)
    assert Event.query.filter_by(code="DEFERRED_ONE").count() == 1


def test_event_deferred_is_still_written_on_rollback(app):
    db.session.add(Event(level="INFO", code="CALLER_ROW", message="x"))
    db.session.flush()
    events.event("WARNING", "DEFERRED_TWO", "hello")
    db.session.rollback()
    assert Event.query.filter_by(code="CALLER_ROW").count() == 0
    assert Event.query.filter_by(code="DEFERRED_TWO").count() == 1


@pytest.fixture
def file_db_app(tmp_path, monkeypatch):
    """App on a file SQLite database with a real connection pool (as in production)."""
    import config
    from app import create_app

    monkeypatch.setattr(config.TestConfig, "SQLALCHEMY_DATABASE_URI",
                        f"sqlite:///{tmp_path / 'state.db'}")
    monkeypatch.setattr(config.TestConfig, "SQLALCHEMY_ENGINE_OPTIONS",
                        {"connect_args": {"check_same_thread": False}})
    application = create_app("testing")
    with application.app_context():
        yield application
        db.session.remove()
        db.engine.dispose()


def test_event_does_not_wait_for_own_write_lock_on_file_db(file_db_app):
    db.session.add(Event(level="INFO", code="CALLER_ROW", message="x"))
    db.session.flush()                       # this connection now holds the write lock
    t0 = time.monotonic()
    events.event("WARNING", "DRIVE_ADOPTED", "re-registered")
    assert time.monotonic() - t0 < 5
    db.session.commit()
    assert Event.query.filter_by(code="DRIVE_ADOPTED").count() == 1
