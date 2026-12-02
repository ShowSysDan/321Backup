"""Scenario tests A: 321Backup never takes over a USB drive it did not initialize.

Only a registered Drive whose filesystem UUID (and serial) AND marker uuid match is
mounted, synced, scrubbed or pruned automatically. Everything else is listed only.
Initialize is manual, typed, and re-checks the device identity right before erasing."""
import pathlib
import json
import os
import shutil
import uuid

import pytest

from app import db
from app.models import Drive, Event, Job
from app.services import drive_manager, kuma, scheduler
from app.services.drives.base import DriveError
from conftest import TODAY, apply_settings, job_log, run_job


def devices():
    return {d["key"]: d for d in drive_manager.current_devices()}


def make_321_stick(app, key, label="321B-FOO", marker=None, extra_night=None):
    """A hand-made 321B-labelled sim device, optionally with a marker and a night folder."""
    d = os.path.join(app.config["SIM_DRIVE_ROOT"], key)
    os.makedirs(os.path.join(d, "fs"), exist_ok=True)
    with open(os.path.join(d, "label"), "w") as fh:
        fh.write(label)
    with open(os.path.join(d, "size_bytes"), "w") as fh:
        fh.write(str(256 * 1024 ** 2))
    if marker is not None:
        os.makedirs(os.path.join(d, "fs", ".321backup"), exist_ok=True)
        with open(os.path.join(d, "fs", ".321backup", "drive.json"), "w") as fh:
            json.dump(marker, fh)
    if extra_night:
        nd = os.path.join(d, "fs", "321backup", "nights", extra_night)
        os.makedirs(nd)
        with open(os.path.join(nd, "precious.txt"), "w") as fh:
            fh.write("not yours")
    return d


def post(client, url, body):
    return client.post(url, json=body)


def test_random_usb_stick_is_only_listed(app, sim_drive, client):
    d = sim_drive("stick", model="SanDisk Cruzer")
    os.makedirs(os.path.join(d, "fs"))
    pathlib.Path(os.path.join(d, "fstype")).write_text("exfat")
    pathlib.Path(os.path.join(d, "fs", "holiday.jpg")).write_text("x")
    drive_manager.poll(app)
    assert devices()["stick"]["kind"] == "foreign"
    assert Drive.query.count() == 0 and Job.query.count() == 0
    assert not os.path.exists(os.path.join(d, ".mounted"))
    # Erasing it needs force AND its serial typed out.
    r = post(client, "/api/devices/initialize", {"device_key": "stick", "name": "X", "confirm": "X"})
    assert r.status_code == 409 and "force" in r.get_json()["error"]
    r = post(client, "/api/devices/initialize", {"device_key": "stick", "name": "X", "confirm": "X",
                                                  "force": True, "confirm_device": "wrong"})
    assert r.status_code == 400
    assert os.path.exists(os.path.join(d, "fs", "holiday.jpg"))


def test_forged_marker_stick_is_never_adopted_synced_or_pruned(app, nights, client):
    """ID-1: a stick with a 321B label and a well-formed marker of unknown uuid."""
    nights.add(TODAY)
    stick = make_321_stick(app, "forged", marker={"uuid": str(uuid.uuid4()), "name": "FOO", "format": 1},
                           extra_night="2020-01-01")
    drive_manager.poll(app)
    dev = devices()["forged"]
    assert dev["kind"] == "adoptable" and dev["drive_id"] is None and dev["marker_name"] == "FOO"
    assert Drive.query.count() == 0
    assert Event.query.filter_by(code="DRIVE_ADOPTABLE").count() == 1
    assert not os.path.exists(os.path.join(stick, ".mounted")), "probed without a read-write mount"
    scheduler.daily_sync(app)
    assert Job.query.filter_by(kind="sync").count() == 0
    drive_manager.poll(app)
    assert Event.query.filter_by(code="DRIVE_ADOPTABLE").count() == 1, "reported once, not every poll"
    assert os.path.exists(os.path.join(stick, "fs", "321backup", "nights", "2020-01-01", "precious.txt"))
    ok, msg = kuma.health(app)
    assert "unregistered" not in msg, "an adoptable drive is listed, not an outage"

    # Adopting takes the name typed twice; then it is a normal drive.
    r = post(client, "/api/devices/adopt", {"device_key": "forged", "name": "Foo-1", "confirm": "Foo"})
    assert r.status_code == 400
    r = post(client, "/api/devices/adopt", {"device_key": "forged", "name": "Foo-1", "confirm": "Foo-1"})
    assert r.status_code == 200, r.get_json()
    drive = Drive.query.filter_by(name="Foo-1").one()
    assert drive.present and devices()["forged"]["kind"] == "drive"
    assert Job.query.filter_by(kind="sync", drive_id=drive.id).count() == 1
    assert Event.query.filter_by(code="DRIVE_ADOPTED").count() == 1


def test_lost_database_reregisters_only_own_markers(app, initialized_drive):
    """The one automatic registration: a marker written by THIS installation for exactly
    this filesystem. A marker from another installation is only 'adoptable'."""
    d = initialized_drive("Blue-1")
    marker_path = os.path.join(app.config["SIM_DRIVE_ROOT"], "blue-1", "fs", ".321backup", "drive.json")
    uid = d.uuid
    db.session.delete(d)
    db.session.commit()
    drive_manager.poll(app)
    again = Drive.query.filter_by(uuid=uid).one()
    assert again.present
    ev = Event.query.filter_by(code="DRIVE_ADOPTED").one()
    assert ev.level == "WARNING"

    db.session.delete(again)
    db.session.commit()
    m = json.loads(pathlib.Path(marker_path).read_text())
    m["install_id"] = str(uuid.uuid4())             # another 321Backup installation
    pathlib.Path(marker_path).write_text(json.dumps(m))
    drive_manager._probe_cache.clear()
    drive_manager.poll(app)
    assert devices()["blue-1"]["kind"] == "adoptable"
    assert Drive.query.filter_by(uuid=uid).first() is None


def test_copied_marker_on_another_stick_is_a_conflict(app, initialized_drive, client):
    """ID-2: a copied marker never re-points a registered drive, and the real drive is
    never offered for erasing."""
    d = initialized_drive("Blue-1")
    root = app.config["SIM_DRIVE_ROOT"]
    marker = json.loads(pathlib.Path(os.path.join(root, "blue-1", "fs", ".321backup", "drive.json")).read_text())
    os.rename(os.path.join(root, "blue-1"), os.path.join(root, ".blue-1-offsite"))
    drive_manager.poll(app)
    make_321_stick(app, "impostor", label="321B-X", marker=marker)
    drive_manager.poll(app)
    db.session.expire_all()
    blue = db.session.get(Drive, d.id)
    dev = devices()["impostor"]
    assert dev["kind"] == "conflict" and dev["drive_name"] == "Blue-1"
    assert blue.fs_uuid == d.fs_uuid and not blue.present, "Blue-1 is not re-pointed"
    assert Event.query.filter_by(code="DRIVE_IDENTITY_CONFLICT").count() == 1
    assert not kuma.health(app)[0]
    r = post(client, "/api/devices/initialize", {"device_key": "impostor", "name": "Z", "confirm": "Z",
                                                  "force": True, "confirm_device": "impostor"})
    assert r.status_code == 409 and "identity" in r.get_json()["error"]

    # The real Blue-1 comes back while the impostor is still docked: Blue-1 is used normally.
    os.rename(os.path.join(root, ".blue-1-offsite"), os.path.join(root, "blue-1"))
    drive_manager.poll(app)
    assert devices()["blue-1"]["kind"] == "drive"
    assert devices()["impostor"]["kind"] == "conflict"
    r = post(client, "/api/devices/accept", {"device_key": "impostor", "confirm": "Blue-1"})
    assert r.status_code == 409 and "in the dock" in r.get_json()["error"]


def test_accepting_a_drive_restored_onto_a_new_ssd(app, initialized_drive, client):
    d = initialized_drive("Blue-1")
    root = app.config["SIM_DRIVE_ROOT"]
    # "Restore Blue-1 onto a new SSD": same files, new serial and filesystem UUID.
    shutil.copytree(os.path.join(root, "blue-1"), os.path.join(root, "new-ssd"))
    pathlib.Path(os.path.join(root, "new-ssd", "fs_uuid")).write_text(str(uuid.uuid4()))
    shutil.rmtree(os.path.join(root, "blue-1"))
    drive_manager.poll(app)
    assert devices()["new-ssd"]["kind"] == "conflict"
    r = post(client, "/api/devices/accept", {"device_key": "new-ssd", "confirm": "blue-1"})
    assert r.status_code == 400
    r = post(client, "/api/devices/accept", {"device_key": "new-ssd", "confirm": "Blue-1"})
    assert r.status_code == 200, r.get_json()
    db.session.expire_all()
    blue = db.session.get(Drive, d.id)
    assert blue.serial == "new-ssd" and blue.present
    assert devices()["new-ssd"]["kind"] == "drive"
    assert Job.query.filter_by(kind="scrub", drive_id=d.id).count() == 1, "its nights are re-checked"


def test_serial_mismatch_on_known_filesystem_is_a_conflict(app, initialized_drive):
    d = initialized_drive("Blue-1")
    root = app.config["SIM_DRIVE_ROOT"]
    os.rename(os.path.join(root, "blue-1"), os.path.join(root, "other-serial"))
    drive_manager.poll(app)
    assert devices()["other-serial"]["kind"] == "conflict"
    with pytest.raises(DriveError, match="serial"):
        with drive_manager.mounted(app, db.session.get(Drive, d.id)):
            pass


def test_dd_clone_next_to_the_original_is_used_by_nobody(app, initialized_drive):
    """ID-3: two devices with the same filesystem UUID: both 'duplicate', no sync."""
    d = initialized_drive("Blue-1")
    root = app.config["SIM_DRIVE_ROOT"]
    shutil.copytree(os.path.join(root, "blue-1"), os.path.join(root, "a-clone"))
    drive_manager.poll(app)
    devs = devices()
    assert devs["blue-1"]["kind"] == devs["a-clone"]["kind"] == "duplicate"
    assert Event.query.filter_by(code="DRIVE_DUPLICATE").count() == 1
    with pytest.raises(DriveError, match="carry the filesystem"):
        with drive_manager.mounted(app, db.session.get(Drive, d.id)):
            pass
    scheduler.daily_sync(app)
    assert Job.query.filter_by(kind="sync").count() == 0
    ok, msg = kuma.health(app)
    assert not ok and "two copies" in msg
    shutil.rmtree(os.path.join(root, "a-clone"))
    drive_manager.poll(app)
    assert devices()["blue-1"]["kind"] == "drive"


def test_dock_pin_ignores_other_disks(app, sim_drive, initialized_drive, client):
    d = initialized_drive("Blue-1")                      # model "Simulated SSD"
    apply_settings(app, {"DRIVE_ALLOWED_MODELS": "Samsung*T7*"})
    sim_drive("t7", model="PSSD T7", vendor="Samsung")
    sim_drive("other", model="Kingston DataTraveler")
    drive_manager.poll(app)
    devs = devices()
    assert devs["t7"]["kind"] == "blank"
    assert devs["other"]["kind"] == "outside_dock" and "DRIVE_ALLOWED_MODELS" in devs["other"]["pin_problem"]
    assert devs["blue-1"]["kind"] == "outside_dock"
    db.session.expire_all()
    assert not db.session.get(Drive, d.id).present, "a registered drive off the pinned dock is not used"
    r = post(client, "/api/devices/initialize", {"device_key": "other", "name": "K", "confirm": "K"})
    assert r.status_code == 409
    job = run_job(app, "initialize", "drive_manager.run_initialize",
                  params={"device_key": "other", "name": "K", "notes": "", "force": False})
    assert job.status == "failed" and "pinned dock" in job.summary
    job = run_job(app, "initialize", "drive_manager.run_initialize",
                  params={"device_key": "t7", "name": "T7-1", "notes": "", "force": False})
    assert job.status == "ok", job_log(job)


def test_initialize_rechecks_identity_including_dev_path(app, sim_drive):
    sim_drive("ssd-a")
    drive_manager.poll(app)
    dev = devices()["ssd-a"]
    expect = {"serial": dev["serial"], "size_bytes": dev["size_bytes"], "dev_path": "/dev/sdz",
              "fs_uuid": "", "model": dev["model"], "kind": "blank"}
    job = run_job(app, "initialize", "drive_manager.run_initialize",
                  params={"device_key": "ssd-a", "name": "A", "notes": "", "force": False, "expect": expect})
    assert job.status == "failed" and "dev_path" in job.summary and "Nothing was erased" in job.summary


def test_blank_looking_device_with_data_needs_the_serial(app, sim_drive, client):
    """ID-7: 'blank' (no filesystem, no partitions) is re-checked before erasing; data
    the listing could not see makes the erase refuse unless the serial was typed."""
    d = sim_drive("crypt")
    os.makedirs(os.path.join(d, "fs"))
    pathlib.Path(os.path.join(d, "fs", "veracrypt-volume")).write_text("random bytes")
    drive_manager.poll(app)
    assert devices()["crypt"]["kind"] == "blank"
    r = post(client, "/api/devices/initialize", {"device_key": "crypt", "name": "C", "confirm": "C"})
    assert r.status_code == 202
    from app.services import jobs
    jobs.run_job_now(app, r.get_json()["job"]["id"])
    job = db.session.get(Job, r.get_json()["job"]["id"])
    assert job.status == "failed" and "not empty" in job.summary
    assert os.path.exists(os.path.join(d, "fs", "veracrypt-volume"))
