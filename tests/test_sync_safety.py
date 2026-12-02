"""Data-safety rules of sync on simulated drives: failing copies must not eat good
nights, symlinks planted on a drive are refused, and a copy is never "verified"
without a real unmount/remount."""
import os
import threading
import time
from datetime import timedelta

import pytest

from app import db
from app.models import Drive, DriveNight, Event
from app.services import drive_manager, jobs
from app.services import sync as sync_mod
from app.services.drives.base import DriveError
from conftest import TODAY, job_log, run_job


def nights_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key, "fs", "321backup", "nights")


def on_drive(app, key="blue-1"):
    return sorted(os.listdir(nights_dir(app, key)))


def sync(app, drive, trigger="manual"):
    from app.models import Job
    job = jobs.submit("sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id},
                      trigger=trigger, dedupe=False)
    jobs.run_job_now(app, job.id)
    db.session.expire_all()
    return db.session.get(Job, job.id)


def test_failing_copies_do_not_keep_pruning(app, nights, initialized_drive, monkeypatch):
    """A drive whose copies keep failing verification loses at most the nights pruned
    for the first failed copy; scheduled syncs then stop pruning until a manual sync."""
    pad = 300_000
    start = TODAY - timedelta(days=10)
    for i in range(3):
        nights.add(start + timedelta(days=i), pad_bytes=pad)
    d = initialized_drive("Blue-1", size_bytes=1_200_000)
    assert sync(app, d, "schedule").status == "ok"
    first = on_drive(app)
    assert len(first) == 3

    real_verify = sync_mod._verify_pending
    monkeypatch.setattr(sync_mod, "_verify_pending", lambda *a, **k: ["hash mismatch: simulated bad bay"])
    nights.add(start + timedelta(days=3), pad_bytes=pad)
    job = sync(app, d, "schedule")
    assert job.status == "failed", job_log(job)
    after_first_failure = on_drive(app)
    assert len(after_first_failure) == 2, "one prune for the failed copy, nothing more"
    assert db.session.get(Drive, d.id).prune_hold

    for i in (4, 5):
        nights.add(start + timedelta(days=i), pad_bytes=pad)
        job = sync(app, d, "schedule")
        assert job.status == "failed", job_log(job)
        assert "pruning is paused" in job_log(job)
        assert on_drive(app) == after_first_failure, "no more good nights are deleted"

    # The bay is fixed; a manual sync prunes again and lifts the hold.
    monkeypatch.setattr(sync_mod, "_verify_pending", real_verify)
    job = sync(app, d, "manual")
    assert job.status == "ok", job_log(job)
    assert db.session.get(Drive, d.id).prune_hold is None
    assert (start + timedelta(days=5)).isoformat() in on_drive(app)


def test_first_failure_stops_the_job(app, nights, initialized_drive, monkeypatch):
    days = nights.days(3)
    d = initialized_drive("Blue-1")
    calls = []

    def verify_first_fails(ctx, p, *a, **k):
        calls.append(p.night)
        return ["simulated mismatch"]
    monkeypatch.setattr(sync_mod, "_verify_pending", verify_first_fails)
    job = sync(app, d)
    assert job.status == "failed"
    assert calls == [days[-1]], "nothing after the first failure is copied or verified"
    assert on_drive(app) == []
    assert Event.query.filter_by(code="NIGHT_VERIFY_FAILED").count() == 1


def test_failed_remount_means_not_verified(app, nights, initialized_drive, monkeypatch):
    """If the drive cannot be unmounted/remounted the copy must not be verified through
    the old mount (page cache); it is discarded."""
    nights.add(TODAY)
    d = initialized_drive("Blue-1")

    def busy(app_, drive):
        raise DriveError("umount: target is busy")
    monkeypatch.setattr(sync_mod.drive_manager, "remount", busy)
    job = sync(app, d)
    assert job.status == "failed", job_log(job)
    assert "could not remount" in job_log(job)
    assert on_drive(app) == []
    assert DriveNight.query.filter_by(drive_id=d.id).count() == 0


def test_symlinked_nights_folder_is_refused(app, nights, initialized_drive, tmp_path):
    victim = tmp_path / "victim"
    old = victim / "2020-01-01"
    old.mkdir(parents=True)
    (old / "precious.dat").write_bytes(b"x" * 1000)
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    nd = nights_dir(app)
    os.rmdir(nd)
    os.symlink(str(victim), nd)
    job = sync(app, d)
    assert job.status == "failed"
    assert "symbolic link" in job.summary
    assert sorted(os.listdir(victim)) == ["2020-01-01"]
    assert (old / "precious.dat").exists()

    scrub = run_job(app, "scrub", "scrub.run_scrub", drive_id=d.id, params={"drive_id": d.id, "nights": None})
    assert scrub.status == "failed" and "symbolic link" in scrub.summary


def test_symlinked_data_root_and_night_are_refused(tmp_path):
    mp = tmp_path / "mnt"
    mp.mkdir()
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "nights").mkdir(parents=True)
    os.symlink(str(elsewhere), str(mp / "321backup"))
    with pytest.raises(DriveError):
        drive_manager.nights_dir(str(mp))
    with pytest.raises(DriveError):
        drive_manager.drive_root(str(mp))
    os.unlink(str(mp / "321backup"))
    nd = drive_manager.nights_dir(str(mp), create=True)
    assert os.path.isdir(nd) and not os.path.islink(nd)
    os.symlink(str(elsewhere), os.path.join(nd, "2026-12-01"))
    with pytest.raises(DriveError):
        drive_manager.night_dir(str(mp), "2026-12-01")


def test_symlinked_marker_dir_is_not_a_marker(tmp_path):
    mp = tmp_path / "mnt"
    mp.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    (real / "drive.json").write_text('{"uuid": "6f1c1c4e-3c55-4c39-9d43-1d1a3b2f7d10", "name": "X"}')
    os.symlink(str(real), str(mp / ".321backup"))
    assert drive_manager.read_marker(str(mp)) is None


def test_job_waits_for_explorer_mount_and_never_shares(app, initialized_drive, monkeypatch):
    d = initialized_drive("Blue-1")
    monkeypatch.setattr(drive_manager, "MOUNT_WAIT_POLL", 0.05)
    req = drive_manager.mounted(app, d, holder="request")
    req.__enter__()
    try:
        assert drive_manager.held_by_request(d)
        with pytest.raises(DriveError, match="explorer"):
            with drive_manager.mounted(app, d, holder="job", wait_seconds=0.2):
                pass

        entered = threading.Event()

        def job_thread():
            with app.app_context():
                with drive_manager.mounted(app, d, holder="job", wait_seconds=5):
                    entered.set()
        t = threading.Thread(target=job_thread)
        t.start()
        time.sleep(0.3)
        assert not entered.is_set(), "the job waits while the explorer holds the drive"
    finally:
        req.__exit__(None, None, None)
    t.join(5)
    assert entered.is_set()
    assert not drive_manager.is_mounted(d)

    with drive_manager.mounted(app, d, holder="job"):
        with pytest.raises(DriveError, match="in use by a job"):
            with drive_manager.mounted(app, d, holder="request"):
                pass
