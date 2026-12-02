"""Simulated dock: initialize, poll insert/remove, sync-on-insert, eject, markers."""
import pathlib
import json
import os

import pytest

from app import db
from app.models import Drive, Event, Job
from app.services import drive_manager
from app.services.drives import get_backend
from app.services.drives.base import fs_label_for
from conftest import apply_settings, job_log, run_job


def devices_by_key():
    return {d["key"]: d for d in drive_manager.current_devices()}


def test_initialize_blank_drive(app, sim_drive):
    sim_drive("ssd-a", 128 * 1024 ** 2, model="Samsung T7", bay="2")
    drive_manager.poll(app)
    dev = devices_by_key()["ssd-a"]
    assert dev["kind"] == "blank" and dev["drive_id"] is None and dev["safe_to_remove"]

    job = run_job(app, "initialize", "drive_manager.run_initialize",
                  params={"device_key": "ssd-a", "name": "Blue-1", "notes": "offsite A", "force": False})
    assert job.status == "ok", job_log(job)
    d = Drive.query.filter_by(name="Blue-1").one()
    assert job.drive_id == d.id
    assert d.present and d.fs_uuid and d.capacity_bytes == 128 * 1024 ** 2 and d.notes == "offsite A"
    assert d.model == "Samsung T7" and d.bay == "2"
    fs = os.path.join(app.config["SIM_DRIVE_ROOT"], "ssd-a", "fs")
    marker = json.loads(pathlib.Path(os.path.join(fs, ".321backup", "drive.json")).read_text())
    assert marker["uuid"] == d.uuid and marker["name"] == "Blue-1" and marker["format"] == 2
    assert marker["fs_uuid"] == d.fs_uuid and marker["install_id"] == drive_manager.install_id()
    assert os.path.isdir(os.path.join(fs, "321backup", "nights"))
    assert pathlib.Path(os.path.join(app.config["SIM_DRIVE_ROOT"], "ssd-a", "label")).read_text().strip() == "321B-Blue-1"
    assert not os.path.exists(os.path.join(app.config["SIM_DRIVE_ROOT"], "ssd-a", ".mounted")), \
        "drives are left unmounted"
    drive_manager.poll(app)
    dev = devices_by_key()["ssd-a"]
    assert dev["kind"] == "drive" and dev["drive_id"] == d.id and dev["safe_to_remove"]
    assert drive_manager.safe_to_remove(d)


def test_initialize_refusals(app, sim_drive, initialized_drive):
    d = initialized_drive("Blue-1")
    # same name again
    sim_drive("other")
    j = run_job(app, "initialize", "drive_manager.run_initialize",
                params={"device_key": "other", "name": "Blue-1", "notes": "", "force": False})
    assert j.status == "failed" and "already exists" in j.summary
    # bad name
    j = run_job(app, "initialize", "drive_manager.run_initialize",
                params={"device_key": "other", "name": "bad name!", "notes": "", "force": False})
    assert j.status == "failed" and "invalid drive name" in j.summary
    # not in the dock
    j = run_job(app, "initialize", "drive_manager.run_initialize",
                params={"device_key": "ghost", "name": "Ghost", "notes": "", "force": False})
    assert j.status == "failed" and "not in the dock" in j.summary
    # already a 321 drive, no force → refused, data untouched
    key = "blue-1"
    j = run_job(app, "initialize", "drive_manager.run_initialize",
                params={"device_key": key, "name": "Red-1", "notes": "", "force": False})
    assert j.status == "failed" and "force required" in j.summary
    assert Drive.query.filter_by(name="Blue-1").one().fs_uuid == d.fs_uuid
    # forced re-initialize: old record kept without fs_uuid, job warns
    j = run_job(app, "initialize", "drive_manager.run_initialize",
                params={"device_key": key, "name": "Red-1", "notes": "", "force": True})
    assert j.status == "warning", job_log(j)
    db.session.expire_all()
    assert db.session.get(Drive, d.id).fs_uuid is None
    assert Drive.query.filter_by(name="Red-1").one().present


def test_label_is_truncated_to_ext4_limit():
    assert fs_label_for("ABCDEFGHIJKL") == "321B-ABCDEFGHIJK"
    assert len(fs_label_for("ABCDEFGHIJKL")) == 16


def test_poll_remove_insert_queues_sync(app, initialized_drive):
    d = initialized_drive("Blue-1")
    root = app.config["SIM_DRIVE_ROOT"]
    drive_manager.poll(app)
    os.rename(os.path.join(root, "blue-1"), os.path.join(root, ".blue-1-out"))
    drive_manager.poll(app)
    db.session.expire_all()
    d = db.session.get(Drive, d.id)
    assert d.present is False and d.device_path is None
    assert Event.query.filter_by(code="DRIVE_REMOVED").count() == 1
    assert "blue-1" not in devices_by_key()

    os.rename(os.path.join(root, ".blue-1-out"), os.path.join(root, "blue-1"))
    drive_manager.poll(app)
    db.session.expire_all()
    assert db.session.get(Drive, d.id).present is True
    assert Event.query.filter_by(code="DRIVE_INSERTED").count() == 1
    jobs = Job.query.filter_by(kind="sync", drive_id=d.id).all()
    assert len(jobs) == 1 and jobs[0].trigger == "insert" and jobs[0].status == "queued"
    assert jobs[0].params_dict == {"drive_id": d.id}
    # polling again changes nothing and queues nothing more
    drive_manager.poll(app)
    assert Job.query.filter_by(kind="sync").count() == 1
    assert not drive_manager.safe_to_remove(db.session.get(Drive, d.id)), "a queued job makes it busy"


def test_insert_sync_uses_scheduler_with_settle_delay(app, initialized_drive, monkeypatch):
    from app.services import scheduler
    calls = []
    monkeypatch.setattr(scheduler, "schedule_once",
                        lambda a, run_at, fn, args: calls.append((run_at, fn, args)) or "id")
    apply_settings(app, {"INSERT_SETTLE_SECONDS": "45"})
    d = initialized_drive("Blue-1")
    root = app.config["SIM_DRIVE_ROOT"]
    drive_manager.poll(app)
    os.rename(os.path.join(root, "blue-1"), os.path.join(root, ".gone"))
    drive_manager.poll(app)
    os.rename(os.path.join(root, ".gone"), os.path.join(root, "blue-1"))
    drive_manager.poll(app)
    # (the SMART reading on insert is queued through the scheduler too: not counted here)
    calls = [c for c in calls if c[1] is drive_manager._insert_sync]
    assert len(calls) == 1
    run_at, fn, args = calls[0]
    assert run_at.tzinfo is not None and args[1] == d.id
    assert Job.query.filter_by(kind="sync").count() == 0, "nothing queued before the settle delay"
    fn(*args)       # the scheduler fires
    assert Job.query.filter_by(kind="sync", trigger="insert").count() == 1


def test_sync_on_insert_disabled(app, initialized_drive):
    apply_settings(app, {"SYNC_ON_INSERT": "false"})
    initialized_drive("Blue-1")
    root = app.config["SIM_DRIVE_ROOT"]
    os.rename(os.path.join(root, "blue-1"), os.path.join(root, ".x"))
    drive_manager.poll(app)
    os.rename(os.path.join(root, ".x"), os.path.join(root, "blue-1"))
    drive_manager.poll(app)
    assert Job.query.filter_by(kind="sync").count() == 0


def test_adopt_from_marker_and_unrecognized(app, initialized_drive, sim_drive):
    d = initialized_drive("Blue-1")
    uuid = d.uuid
    db.session.delete(d)
    db.session.commit()
    drive_manager._probe_cache.clear()
    drive_manager.poll(app)
    adopted = Drive.query.filter_by(uuid=uuid).one()
    assert adopted.name == "Blue-1" and adopted.present
    # A 321-labelled filesystem with no marker is "unrecognized" and never adopted.
    dd = sim_drive("strange")
    pathlib.Path(os.path.join(dd, "label")).write_text("321B-Strange")
    os.makedirs(os.path.join(dd, "fs"))
    drive_manager.poll(app)
    assert devices_by_key()["strange"]["kind"] == "unrecognized"
    assert Event.query.filter_by(code="DRIVE_UNRECOGNIZED").count() == 1
    foreign = sim_drive("foreign")
    pathlib.Path(os.path.join(foreign, "fstype")).write_text("exfat")
    drive_manager.poll(app)
    assert devices_by_key()["foreign"]["kind"] == "foreign"


def test_mounted_context_and_eject(app, initialized_drive):
    d = initialized_drive("Blue-1")
    mflag = os.path.join(app.config["SIM_DRIVE_ROOT"], "blue-1", ".mounted")
    with drive_manager.mounted(app, d) as mp:
        assert os.path.exists(mflag) and drive_manager.is_mounted(d)
        with drive_manager.mounted(app, d) as mp2:     # re-entrant
            assert mp2 == mp
        assert os.path.exists(mflag)
        ok, msg = drive_manager.eject(app, d)
        assert not ok and "in use" in msg
        assert not drive_manager.safe_to_remove(d)
    assert not os.path.exists(mflag) and not drive_manager.is_mounted(d)
    with pytest.raises(RuntimeError):
        with drive_manager.mounted(app, d):
            raise RuntimeError("job failed")
    assert not os.path.exists(mflag), "unmounted even when the job raised"
    # left mounted by hand → eject unmounts
    get_backend(app).mount(get_backend(app).find("blue-1"))
    ok, msg = drive_manager.eject(app, d)
    assert ok and not os.path.exists(mflag)


def test_mount_refuses_wrong_marker(app, initialized_drive):
    d = initialized_drive("Blue-1")
    marker = os.path.join(app.config["SIM_DRIVE_ROOT"], "blue-1", "fs", ".321backup", "drive.json")
    m = json.loads(pathlib.Path(marker).read_text())
    m["uuid"] = "00000000-0000-0000-0000-000000000000"
    pathlib.Path(marker).write_text(json.dumps(m))
    with pytest.raises(Exception, match="carries drive"):
        with drive_manager.mounted(app, d):
            pass


def test_rename_rewrites_marker_on_next_mount(app, initialized_drive):
    d = initialized_drive("Blue-1")
    d.name = "Green-7"
    db.session.commit()
    with drive_manager.mounted(app, d) as mp:
        assert drive_manager.read_marker(mp)["name"] == "Green-7"
