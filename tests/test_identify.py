"""Identify (slow blink of a bay's light by reading) and "Which drive do I take?".

The privileged helper's identify verb is run with fake lsblk/findmnt/dd (no real disk is
read); the app side runs on the sim backend, with fake helper processes where the
process handling itself is tested."""
from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import time
from datetime import date, datetime, timedelta

import pytest

from conftest import ROOT, apply_settings

from app import db
from app.models import Drive, DriveNight, Event, Job, SourceNight
from app.services import drive_manager, identify, jobs, take
from app.services.drives.base import DeviceInfo, DriveError
from app.services.drives.linux import LinuxBackend

HELPER = os.path.join(ROOT, "deploy", "321backup-helper")
J = {"Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def _no_start_interval(monkeypatch):
    """Most tests start several blinks in a row; the rate limit has its own test."""
    monkeypatch.setattr(identify, "MIN_START_INTERVAL", 0.0)


# ── The helper verb, with fake tools ─────────────────────────────────────

@pytest.fixture
def ihelper(tmp_path):
    """deploy/321backup-helper with fake lsblk/findmnt/swapon/udevadm/logger/dd; /dev/sdz
    counts as a block device and /sys/block lives in tmp_path. Nothing real is read."""
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "lsblk").write_text("""#!/bin/bash
case "$*" in
  *"-dno TRAN"*) echo "${FAKE_TRAN:-usb}" ;;
  *"-dno VENDOR"*) echo "Blackmagic" ;;
  *"-dno MODEL"*) echo "MultiDock" ;;
  *"-ndo TYPE"*) echo "${FAKE_TYPE:-disk}" ;;
  *"-dno SERIAL"*) cat "${FAKE_SERIAL_FILE:-/dev/null}" 2>/dev/null || true ;;
  *"-nrpo NAME /dev/"*) echo "$3"; [[ -n "$FAKE_MOUNTED" && -e "$FAKE_MOUNTED" ]] && echo "${3}1"; exit 0 ;;
  *"-nrso NAME,TYPE"*)
     if [[ -n "$FAKE_SYSTEM_DISK" && "$*" == *"/dev/${FAKE_SYSTEM_DISK}"* ]]; then
       echo "${FAKE_SYSTEM_DISK}2 part"; echo "${FAKE_SYSTEM_DISK} disk"; fi ;;
  *) exit 0 ;;
esac
""")
    (fake / "findmnt").write_text("""#!/bin/bash
if [[ "$*" == *"--source"* ]]; then
  [[ -n "$FAKE_MOUNTED" && -e "$FAKE_MOUNTED" && "$*" == *"/dev/sdz1"* ]] && echo /mnt/321backup/x
  exit 0
fi
if [[ -n "$FAKE_SYSTEM_DISK" && "$*" == *"--target /"* ]]; then echo "/dev/${FAKE_SYSTEM_DISK}2"; else echo overlay; fi
""")
    (fake / "swapon").write_text("#!/bin/sh\nexit 0\n")
    (fake / "logger").write_text("#!/bin/sh\nexit 0\n")
    (fake / "udevadm").write_text("#!/bin/sh\necho ID_VENDOR_ID=1edb\necho ID_MODEL_ID=be55\n")
    (fake / "mountpoint").write_text("#!/bin/sh\nexit 1\n")
    # dd records its pid and arguments, then "reads" (sleeps) under the same pid.
    (fake / "dd").write_text(f"""#!/bin/bash
echo "$$ $*" >> {tmp_path}/dd.log
[[ -n "$FAKE_GONE" && -e "$FAKE_GONE" ]] && exit 1
[[ -n "$FAKE_DD_IGNORE_TERM" ]] && trap '' TERM
exec sleep "${{FAKE_DD_SECONDS:-0.2}}"
""")
    for f in fake.iterdir():
        f.chmod(0o755)
    sysb = tmp_path / "sys" / "sdz"
    sysb.mkdir(parents=True)
    (sysb / "size").write_text("1953525168\n")      # 1 TB in 512-byte sectors
    conf = tmp_path / "helper.conf"
    src = pathlib.Path(HELPER).read_text()
    for old, new in (
        ("export PATH=/usr/local/sbin", f"export PATH={fake}:/usr/local/sbin"),
        ("readonly CONF=/etc/321backup/helper.conf", f"readonly CONF={conf}"),
        ("readonly LOCK_FILE=/run/321backup-helper.lock", f"readonly LOCK_FILE={tmp_path}/lock"),
        ("readonly SYS_BLOCK=/sys/block", f"readonly SYS_BLOCK={tmp_path}/sys"),
        ('is_block()   { [[ -b "$1" ]]; }', 'is_block()   { [[ "$1" == /dev/sdz && ! -e "${FAKE_GONE:-/nonexistent}" ]]; }'),
        ('[[ $EUID -eq 0 ]] || die "must run as root (via sudo)"', ":"),
    ):
        assert old in src, old
        src = src.replace(old, new, 1)
    script = tmp_path / "helper"
    script.write_text(src)
    script.chmod(0o755)

    def env(extra=None):
        return dict(os.environ, **(extra or {}))

    def run(*args, extra=None, timeout=30):
        return subprocess.run(["bash", str(script), *args], capture_output=True, text=True,
                              env=env(extra), timeout=timeout)

    def start(*args, extra=None):
        return subprocess.Popen(["bash", str(script), *args], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=env(extra))

    run.start = start
    run.dd_log = tmp_path / "dd.log"
    run.tmp = tmp_path
    return run


def _dd_lines(h) -> list[str]:
    return h.dd_log.read_text().splitlines() if h.dd_log.exists() else []


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def test_helper_syntax_and_usage():
    subprocess.run(["bash", "-n", HELPER], check=True)
    assert "identify <disk> <seconds> <on_ms> <off_ms>" in pathlib.Path(HELPER).read_text()


def test_helper_identify_reads_only_and_ends_on_time(ihelper):
    t0 = time.monotonic()
    r = ihelper("identify", "/dev/sdz", "2", "300", "300", extra={"FAKE_DD_SECONDS": "5"})
    took = time.monotonic() - t0
    assert r.returncode == 0, r.stderr
    assert 1.5 < took < 6, took
    lines = _dd_lines(ihelper)
    assert len(lines) >= 2, "one dd per ON phase (a 5 s dd is cut at the phase end)"
    for line in lines:
        args = line.split()[1:]
        assert args[:4] == ["if=/dev/sdz", "of=/dev/null", "bs=1M", "iflag=direct"], line
        assert not any(a.startswith("of=/dev/sd") for a in args), "never writes to the disk"
        skip = int(next(a for a in args if a.startswith("skip=")).split("=")[1])
        count = int(next(a for a in args if a.startswith("count=")).split("=")[1])
        assert 0 <= skip and skip + count <= 1953525168 // 2048
    # offsets are random, so not every ON phase reads the same (cached) blocks
    assert len({line.split()[5] for line in lines}) > 1


@pytest.mark.parametrize("args", [
    ("/dev/sdz", "0", "1000", "1000"),
    ("/dev/sdz", "301", "1000", "1000"),
    ("/dev/sdz", "030", "1000", "1000"),
    ("/dev/sdz", "30s", "1000", "1000"),
    ("/dev/sdz", "-5", "1000", "1000"),
    ("/dev/sdz", "30", "99", "1000"),
    ("/dev/sdz", "30", "1000", "5001"),
    ("/dev/sdz", "30", "1e3", "1000"),
    ("/dev/sdz", "30", "1000", " 1000"),
    ("/dev/sdz1", "30", "1000", "1000"),              # a partition, not the whole disk
    ("/dev/sda;reboot", "30", "1000", "1000"),
    ("/dev/disk/by-id/usb-x", "30", "1000", "1000"),
    ("/dev/sdz", "30", "1000"),                       # wrong argument count
    ("/dev/sdz", "30", "1000", "1000", "extra"),
])
def test_helper_identify_refuses_bad_arguments(ihelper, args):
    r = ihelper("identify", *args)
    assert r.returncode != 0
    assert not _dd_lines(ihelper), "nothing was read"


@pytest.mark.parametrize("extra,msg", [
    ({"FAKE_TRAN": "sata"}, "not a USB disk"),
    ({"FAKE_SYSTEM_DISK": "sdz"}, "backs a system filesystem"),
    ({"FAKE_TYPE": "part"}, "is not a disk"),
])
def test_helper_identify_refuses_wrong_disks(ihelper, extra, msg):
    r = ihelper("identify", "/dev/sdz", "5", "1000", "1000", extra=extra)
    assert r.returncode == 1 and msg in r.stderr
    assert not _dd_lines(ihelper)


def test_helper_identify_respects_the_dock_pin(ihelper):
    (ihelper.tmp / "helper.conf").write_text("DRIVE_ALLOWED_USB_IDS=174c:55aa\n")
    r = ihelper("identify", "/dev/sdz", "5", "1000", "1000")
    assert r.returncode == 1 and "not the pinned dock" in r.stderr
    (ihelper.tmp / "helper.conf").write_text("DRIVE_ALLOWED_USB_IDS=1edb:be55\n")
    assert ihelper("identify", "/dev/sdz", "1", "100", "100").returncode == 0


def test_helper_identify_releases_the_lock_and_stops_on_sigterm(ihelper):
    p = ihelper.start("identify", "/dev/sdz", "60", "1000", "1000", extra={"FAKE_DD_SECONDS": "30"})
    try:
        deadline = time.monotonic() + 10
        while not _dd_lines(ihelper) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _dd_lines(ihelper), "identify started reading"
        # Another verb is not blocked by the blink (the lock was released after validation).
        t0 = time.monotonic()
        r = ihelper("umount", "/mnt/321backup/abc", timeout=20)
        assert r.returncode == 0, r.stderr
        assert time.monotonic() - t0 < 5
        t0 = time.monotonic()
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=5)
        assert time.monotonic() - t0 < 3, "SIGTERM stops the blink at once"
        assert p.returncode == 0
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate()
    time.sleep(0.2)
    pids = [int(line.split()[0]) for line in _dd_lines(ihelper)]
    assert pids and not any(_alive(pid) for pid in pids), "no stray dd is left running"


def test_helper_identify_stops_when_the_disk_is_gone(ihelper):
    gone = ihelper.tmp / "gone"
    p = ihelper.start("identify", "/dev/sdz", "60", "300", "300",
                      extra={"FAKE_GONE": str(gone)})
    try:
        time.sleep(0.5)
        gone.write_text("")
        p.communicate(timeout=10)
        assert p.returncode == 0
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate()


# ── Linux backend: argv ──────────────────────────────────────────────────

def _dev(path="/dev/sdb"):
    return DeviceInfo(key="S1", dev_path=path, part_path=None, serial="S1", model="m", size_bytes=10 ** 9,
                      fs_type=None, fs_label=None, fs_uuid=None, mountpoint=None, bay="usb 2.1")


def test_linux_identify_argv_and_process(monkeypatch):
    be = LinuxBackend(helper="/usr/local/sbin/321backup-helper", owner="backup321")
    assert be.identify_argv(_dev(), 30, 1000, 1000) == ["identify", "/dev/sdb", "30", "1000", "1000"]
    for bad in ((0, 1000, 1000), (301, 1000, 1000), (30, 99, 1000), (30, 1000, 5001), (True, 1000, 1000),
                ("30", 1000, 1000)):
        with pytest.raises(DriveError):
            be.identify_argv(_dev(), *bad)
    with pytest.raises(DriveError):
        be.identify_argv(_dev("/dev/sdb1"), 30, 1000, 1000)
    seen = {}

    class FakePopen:
        def __init__(self, argv, **kw):
            seen["argv"], seen["kw"] = argv, kw
    monkeypatch.setattr("app.services.drives.linux.subprocess.Popen", FakePopen)
    be.identify_process(_dev(), 30, 1000, 1000)
    assert seen["argv"] == ["sudo", "-n", "/usr/local/sbin/321backup-helper", "identify", "/dev/sdb",
                            "30", "1000", "1000"]
    assert seen["kw"]["start_new_session"] is True, "sudo only relays SIGTERM from outside the group"
    assert seen["kw"]["stdin"] == subprocess.DEVNULL
    assert seen["kw"]["stdout"] == subprocess.PIPE, "the helper says 'blinking' there"


# ── App: identify service (sim backend) ──────────────────────────────────

@pytest.fixture
def dock(app, initialized_drive, sim_drive):
    """Two registered drives and a blank SSD in the dock, polled."""
    apply_settings(app, {"SYNC_ON_INSERT": "false"})
    a = initialized_drive("Blue-1", key="blue")
    b = initialized_drive("Red-2", key="red")
    sim_drive("blankssd", bay="usb 2.4")
    for key, bay in (("blue", "usb 2.1"), ("red", "usb 2.2")):
        pathlib.Path(app.config["SIM_DRIVE_ROOT"], key, "bay").write_text(bay)
    drive_manager.poll(app)
    return a, b


def _key_of(drive_id):
    return next(d["key"] for d in drive_manager.current_devices() if d.get("drive_id") == drive_id)


def test_identify_api_single_at_a_time(app, client, dock):
    a, b = dock
    r = client.post("/api/identify", json={"drive_id": a.id}, headers=J)
    assert r.status_code == 200, r.get_json()
    st = r.get_json()["identify"]
    assert st["drive_name"] == "Blue-1" and st["bay"] == "usb 2.1" and st["seconds"] == 30
    assert st["on_ms"] == 500 and st["off_ms"] == 3000 and 28 <= st["seconds_left"] <= 30
    ev = Event.query.filter_by(code="DRIVE_IDENTIFY").one()
    assert ev.level == "INFO" and "Blue-1" in ev.message and "127.0.0.1" in ev.message

    devs = client.get("/api/devices").get_json()
    assert {d["key"]: d["identifying"] for d in devs["devices"]} == {"blue": True, "red": False, "blankssd": False}
    assert devs["identify"]["drive_id"] == a.id
    assert client.get("/api/status").get_json()["identify"]["drive_id"] == a.id

    # A second identify replaces the first: only one bay blinks.
    r = client.post("/api/identify", json={"device_key": "blankssd", "seconds": 5}, headers=J)
    assert r.status_code == 200
    st = client.get("/api/identify").get_json()["identify"]
    assert st["device_key"] == "blankssd" and st["drive_id"] is None and st["seconds"] == 5

    r = client.post("/api/identify/stop", json={}, headers=J)
    assert r.status_code == 200 and r.get_json()["stopped"]["device_key"] == "blankssd"
    assert identify.status() is None
    assert client.post("/api/identify/stop", json={}, headers=J).get_json()["stopped"] is None


@pytest.mark.parametrize("body,code", [
    ({}, 400),
    ({"device_key": ""}, 400),
    ({"device_key": 5}, 400),
    ({"device_key": "x" * 600}, 400),
    ({"device_key": "nope"}, 409),
    ({"drive_id": "abc"}, 400),
    ({"drive_id": True}, 400),
    ({"drive_id": 999}, 404),
    ({"device_key": "blankssd", "seconds": 0}, 400),
    ({"device_key": "blankssd", "seconds": 301}, 400),
    ({"device_key": "blankssd", "seconds": "30"}, 400),
    ({"device_key": "blankssd", "seconds": True}, 400),
])
def test_identify_api_validation(client, dock, body, code):
    assert client.post("/api/identify", json=body, headers=J).status_code == code
    assert identify.status() is None


def test_identify_api_needs_json(client, dock):
    r = client.post("/api/identify", data="device_key=blankssd",
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code in (400, 415)
    assert identify.status() is None


def test_identify_refuses_offsite_and_busy_drives(app, client, dock):
    a, b = dock
    os.rename(os.path.join(app.config["SIM_DRIVE_ROOT"], "red"), os.path.join(app.config["SIM_DRIVE_ROOT"], ".red"))
    drive_manager.poll(app)
    r = client.post("/api/identify", json={"drive_id": b.id}, headers=J)
    assert r.status_code == 409 and "not in the dock" in r.get_json()["error"]

    db.session.add(Job(kind="sync", handler="sync.run_sync", drive_id=a.id, status="running",
                       started_at=datetime.utcnow()))
    db.session.commit()
    r = client.post("/api/identify", json={"drive_id": a.id}, headers=J)
    assert r.status_code == 409
    assert r.get_json()["error"].startswith("Blue-1 is copying right now — its light is already busy")
    Job.query.filter_by(drive_id=a.id, kind="sync").update({"status": "queued"})
    db.session.commit()
    r = client.post("/api/identify", json={"drive_id": a.id}, headers=J)
    assert r.status_code == 409 and "waiting for a sync" in r.get_json()["error"]
    assert identify.status() is None


def test_identify_refuses_a_mounted_drive(app, client, dock):
    a, _b = dock
    with drive_manager.mounted(app, a, holder="request"):
        r = client.post("/api/identify", json={"drive_id": a.id}, headers=J)
        assert r.status_code == 409 and "busy" in r.get_json()["error"]


def test_identify_stops_when_a_job_starts_or_mounts(app, client, dock):
    a, b = dock
    jobs.register_handler("test.noop", lambda ctx, **kw: "nothing")
    assert client.post("/api/identify", json={"drive_id": a.id}, headers=J).status_code == 200
    job = jobs.submit("scrub", "test.noop", drive_id=b.id, params={}, dedupe=False)
    jobs.run_job_now(app, job.id)
    assert identify.status() is not None, "a job on another drive leaves it blinking"
    job = jobs.submit("scrub", "test.noop", drive_id=a.id, params={}, dedupe=False)
    jobs.run_job_now(app, job.id)
    assert identify.status() is None, "a job on the blinking drive stops it"

    assert client.post("/api/identify", json={"drive_id": a.id}, headers=J).status_code == 200
    with drive_manager.mounted(app, a):
        assert identify.status() is None, "mounting the drive stops it"

    assert client.post("/api/identify", json={"device_key": "blankssd"}, headers=J).status_code == 200
    job = jobs.submit("initialize", "test.noop", params={"device_key": "blankssd"}, dedupe=False)
    jobs.run_job_now(app, job.id)
    assert identify.status() is None, "initializing the blinking device stops it"


def test_identify_stops_on_removal_queued_job_and_expiry(app, client, dock):
    a, _b = dock
    assert client.post("/api/identify", json={"drive_id": a.id}, headers=J).status_code == 200
    os.rename(os.path.join(app.config["SIM_DRIVE_ROOT"], "blue"), os.path.join(app.config["SIM_DRIVE_ROOT"], ".blue"))
    drive_manager.poll(app)
    assert identify.status() is None, "removed from the dock"

    assert client.post("/api/identify", json={"device_key": "red"}, headers=J).status_code == 200
    jobs.register_handler("test.noop", lambda ctx, **kw: "nothing")
    jobs.submit("sync", "test.noop", drive_id=_b_id(), params={}, dedupe=False)
    drive_manager.poll(app)
    assert identify.status() is None, "a job was queued for it"

    assert client.post("/api/identify", json={"device_key": "blankssd"}, headers=J).status_code == 200
    identify._state["deadline"] = time.monotonic() - 1
    assert identify.status() is None, "time is up"


def _b_id():
    return Drive.query.filter_by(name="Red-2").one().id


def test_identify_uses_the_settings(app, client, dock):
    apply_settings(app, {"IDENTIFY_SECONDS": "12", "IDENTIFY_ON_MS": "1500", "IDENTIFY_OFF_MS": "700"})
    st = client.post("/api/identify", json={"device_key": "blankssd"}, headers=J).get_json()["identify"]
    assert (st["seconds"], st["on_ms"], st["off_ms"]) == (12, 1500, 700)
    r = client.put("/api/settings", json={"IDENTIFY_ON_MS": "50"}, headers=J)
    assert r.status_code == 400
    r = client.put("/api/settings", json={"IDENTIFY_OFF_MS": "2000"}, headers=J)
    assert r.status_code == 200 and app.config["IDENTIFY_OFF_MS"] == 2000
    from app.services.settings_service import SCHEMA_MAP
    for k in ("IDENTIFY_SECONDS", "IDENTIFY_ON_MS", "IDENTIFY_OFF_MS"):
        assert SCHEMA_MAP[k]["group"] == "Drives" and not SCHEMA_MAP[k].get("locked")


# ── App: the helper process is stopped and reaped ───────────────────────

FAKE_BLINK = "trap 'exit 0' TERM; while :; do sleep 0.05; done"


def _fake_proc(script):
    def make(dev, seconds, on_ms, off_ms):
        return subprocess.Popen(["bash", "-c", script], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
    return make


def test_identify_process_is_stopped_and_reaped(app, client, dock, monkeypatch):
    from app.services.drives import get_backend
    be = get_backend(app)
    monkeypatch.setattr(be, "identify_process", _fake_proc(FAKE_BLINK))
    assert client.post("/api/identify", json={"device_key": "blankssd"}, headers=J).status_code == 200
    p1 = identify._state["proc"]
    assert p1.poll() is None
    assert client.post("/api/identify", json={"device_key": "red"}, headers=J).status_code == 200
    assert p1.returncode is not None, "the first blink was stopped and reaped"
    p2 = identify._state["proc"]
    identify.shutdown()                       # what atexit does when 321Backup stops
    assert p2.returncode is not None and identify.status() is None

    # A helper that ends by itself is reaped by status() / the dock poll.
    monkeypatch.setattr(be, "identify_process", _fake_proc("sleep 1.6; exit 0"))
    assert client.post("/api/identify", json={"device_key": "red"}, headers=J).status_code == 200
    p3 = identify._state["proc"]
    time.sleep(0.5)
    drive_manager.poll(app)
    assert identify.status() is None and p3.returncode == 0


def test_identify_reports_a_helper_refusal(app, client, dock, monkeypatch):
    from app.services.drives import get_backend
    monkeypatch.setattr(get_backend(app), "identify_process",
                        _fake_proc("echo '321backup-helper: /dev/sdz is not a USB disk' >&2; exit 1"))
    r = client.post("/api/identify", json={"device_key": "blankssd"}, headers=J)
    assert r.status_code == 409 and "not a USB disk" in r.get_json()["error"]
    assert identify.status() is None
    assert not Event.query.filter_by(code="DRIVE_IDENTIFY").first()


# ── Which drive do I take? ───────────────────────────────────────────────

D1, D2, D3 = date(2026, 11, 29), date(2026, 11, 30), date(2026, 12, 1)


def _source(*nights):
    for n in nights:
        db.session.add(SourceNight(night=n, path=f"/x/{n}", valid=True, present=True, log_status="done"))
    db.session.commit()


def _nights(drive, *nights, status="ok"):
    for n in nights:
        db.session.add(DriveNight(drive_id=drive.id, night=n, status=status, origin="copied"))
    db.session.commit()
    db.session.expire_all()


def _in_dock_since(drive, hours):
    drive.inserted_at = datetime.utcnow() - timedelta(hours=hours)
    db.session.commit()


def test_take_prefers_up_to_date_then_longest_in_dock(app, client, dock):
    a, b = dock
    _source(D1, D2, D3)
    _nights(a, D1, D2, D3)
    _nights(b, D2, D3)
    _in_dock_since(a, 2)
    _in_dock_since(b, 50)
    r = client.get("/api/take-suggestion").get_json()
    assert r["drive"]["name"] == "Red-2" and r["drive"]["bay"] == "usb 2.2"
    assert r["drive"]["newest_night"] == "2026-12-01" and r["drive"]["up_to_date"]
    assert r["drive"]["device_key"] == "red"
    assert "longest" in r["reason"] and r["warnings"] == []
    assert [o["name"] for o in r["others"]] == ["Blue-1"] and r["others"][0]["ok"]

    # Red-2 goes off-site and comes back: now Blue-1 has been in the dock longer.
    root = app.config["SIM_DRIVE_ROOT"]
    os.rename(os.path.join(root, "red"), os.path.join(root, ".red"))
    drive_manager.poll(app)
    os.rename(os.path.join(root, ".red"), os.path.join(root, "red"))
    drive_manager.poll(app)
    db.session.expire_all()
    assert db.session.get(Drive, b.id).inserted_at > db.session.get(Drive, a.id).inserted_at
    assert client.get("/api/take-suggestion").get_json()["drive"]["name"] == "Blue-1"


def test_take_stale_drive_loses_to_up_to_date(app, client, dock):
    a, b = dock
    _source(D2, D3)
    _nights(a, D1, D2)                       # Blue-1 missed last night
    _nights(b, D2, D3)
    _in_dock_since(a, 100)
    _in_dock_since(b, 1)
    r = client.get("/api/take-suggestion").get_json()
    assert r["drive"]["name"] == "Red-2"
    blue = r["others"][0]
    assert blue["reason"] == "Blue-1: newest night 2026-11-30 is older than headset's 2026-12-01"

    # Nothing up to date: the best older drive is offered, with a warning.
    _nights(a, D3, status="corrupt")
    DriveNight.query.filter_by(drive_id=b.id, night=D3).delete()
    db.session.commit()
    db.session.expire_all()
    r = client.get("/api/take-suggestion").get_json()
    assert r["drive"]["name"] == "Red-2" and not r["drive"]["up_to_date"]
    assert r["warnings"] and "Sync now" in r["warnings"][0]
    assert "is corrupt" in r["others"][0]["reason"]


def test_take_reasons_when_no_drive_qualifies(app, client, dock):
    a, b = dock
    _source(D2, D3)
    _nights(a, D2, D3)
    _nights(b, D2)
    db.session.add(Job(kind="sync", handler="sync.run_sync", drive_id=a.id, status="running",
                       started_at=datetime.utcnow()))
    db.session.add(Job(kind="sync", handler="sync.run_sync", drive_id=b.id, status="queued"))
    db.session.commit()
    r = client.get("/api/take-suggestion").get_json()
    assert r["drive"] is None and "No drive in the dock is ready" in r["reason"]
    assert [o["reason"] for o in r["others"]] == [
        "Blue-1: copying now",
        "Red-2: newest night 2026-11-30 is older than headset's 2026-12-01 — a copy is queued",
    ]


@pytest.mark.parametrize("change,reason", [
    (lambda d: setattr(d, "prune_hold", "copy failed"), "pruning is paused"),
    (lambda d: setattr(d, "fsck_problem", "e2fsck exit 4"), "filesystem needs a repair"),
    (lambda d: setattr(d, "unsafe_removal_at", datetime.utcnow()), "needs a repair first"),
    (lambda d: setattr(d, "last_sync_status", "failed"), "last sync failed"),
])
def test_take_skips_unhealthy_drives(app, client, dock, change, reason):
    a, b = dock
    _source(D3)
    _nights(a, D3)
    _nights(b, D3)
    _in_dock_since(a, 100)
    change(db.session.get(Drive, a.id))
    db.session.commit()
    r = client.get("/api/take-suggestion").get_json()
    assert r["drive"]["name"] == "Red-2"
    assert reason in r["others"][0]["reason"] and not r["others"][0]["ok"]


def test_take_skips_mounted_and_corrupt_newest(app, client, dock):
    a, b = dock
    _source(D3)
    _nights(a, D2, D3)
    _nights(b, D2)
    _nights(b, D3, status="corrupt")
    with drive_manager.mounted(app, a, holder="request"):
        r = client.get("/api/take-suggestion").get_json()
        assert r["drive"] is None
        reasons = {o["name"]: o["reason"] for o in r["others"]}
        assert "in use" in reasons["Blue-1"]
        assert "2026-12-01 is corrupt" in reasons["Red-2"]


def test_take_only_drive_in_dock_is_a_warning(app, client, dock):
    a, b = dock
    _source(D3)
    _nights(a, D3)
    os.rename(os.path.join(app.config["SIM_DRIVE_ROOT"], "red"), os.path.join(app.config["SIM_DRIVE_ROOT"], ".red"))
    drive_manager.poll(app)
    r = client.get("/api/take-suggestion").get_json()
    assert r["drive"]["name"] == "Blue-1" and r["present"] == 1
    assert "only drive in the dock — taking it leaves nothing to copy tonight" in r["warnings"][0]


def test_take_none_present(app, client):
    r = client.get("/api/take-suggestion")
    assert r.status_code == 200
    body = r.get_json()
    assert body["drive"] is None and body["present"] == 0 and "No 321Backup drive" in body["reason"]


def test_inserted_at_column_and_poll(app, dock):
    a, _b = dock
    assert db.session.get(Drive, a.id).inserted_at is not None, "set at initialize"
    assert "inserted_at" in a.to_dict()
    assert take.suggest(app)["present"] == 2


def test_pages_show_identify_buttons(app, client, dock):
    a, _b = dock
    assert b'data-drive-action="identify"' in client.get("/drives").data
    assert b'data-drive-action="identify"' in client.get(f"/drives/{a.id}").data
    assert b"btn-take" in client.get("/").data


# ── Regression tests for the review findings ─────────────────────────────

def test_helper_identify_says_blinking_only_after_its_checks(ihelper):
    r = ihelper("identify", "/dev/sdz", "1", "100", "100")
    assert r.returncode == 0 and r.stdout.strip() == "blinking"
    r = ihelper("identify", "/dev/sdz", "1", "100", "100", extra={"FAKE_TRAN": "sata"})
    assert r.returncode == 1 and "blinking" not in r.stdout


def test_helper_identify_ignores_the_wall_clock(ihelper):
    """A clock step back (NTP/RTC) must not stretch the blink: timing uses /proc/uptime."""
    fake_date = ihelper.tmp / "fakebin" / "date"
    fake_date.write_text("#!/bin/sh\necho 1000000000000000000\n")   # a fixed, far-off wall clock
    fake_date.chmod(0o755)
    t0 = time.monotonic()
    r = ihelper("identify", "/dev/sdz", "2", "300", "300", extra={"FAKE_DD_SECONDS": "5"}, timeout=20)
    assert r.returncode == 0, r.stderr
    assert time.monotonic() - t0 < 6
    assert len(_dd_lines(ihelper)) <= 4, "at most ceil(2000 / 600) ON phases"


def test_helper_identify_kills_a_dd_that_ignores_sigterm(ihelper):
    t0 = time.monotonic()
    r = ihelper("identify", "/dev/sdz", "1", "300", "300",
                extra={"FAKE_DD_SECONDS": "30", "FAKE_DD_IGNORE_TERM": "1"}, timeout=40)
    assert r.returncode == 0, r.stderr
    assert time.monotonic() - t0 < 8, "timeout -k 2 kills it"
    pids = [int(line.split()[0]) for line in _dd_lines(ihelper)]
    time.sleep(0.2)
    assert pids and not any(_alive(pid) for pid in pids)


def test_helper_identify_stops_when_something_is_mounted(ihelper):
    mounted = ihelper.tmp / "mounted"
    p = ihelper.start("identify", "/dev/sdz", "60", "300", "300", extra={"FAKE_MOUNTED": str(mounted)})
    try:
        time.sleep(0.5)
        assert p.poll() is None
        mounted.write_text("")
        p.communicate(timeout=10)
        assert p.returncode == 0
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate()


def test_helper_identify_stops_when_the_disk_was_replaced(ihelper):
    seq = ihelper.tmp / "sys" / "sdz" / "diskseq"
    seq.write_text("17\n")
    serial = ihelper.tmp / "serial"
    serial.write_text("S1\n")
    p = ihelper.start("identify", "/dev/sdz", "60", "300", "300", extra={"FAKE_SERIAL_FILE": str(serial)})
    try:
        time.sleep(0.5)
        assert p.poll() is None
        seq.write_text("18\n")                    # another disk got the same name
        p.communicate(timeout=10)
        assert p.returncode == 0
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate()


def test_helper_identify_does_not_wait_long_for_the_lock(ihelper):
    lock = ihelper.tmp / "lock"
    holder = subprocess.Popen(["flock", str(lock), "sleep", "30"])
    try:
        time.sleep(0.3)
        t0 = time.monotonic()
        r = ihelper("identify", "/dev/sdz", "5", "1000", "1000", timeout=30)
        assert r.returncode == 1 and "another drive operation" in r.stderr
        assert time.monotonic() - t0 < 6
        assert not _dd_lines(ihelper)
    finally:
        holder.kill()
        holder.wait()


def _ready_proc(script):
    def make(dev, seconds, on_ms, off_ms):
        return subprocess.Popen(["bash", "-c", script], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
    return make


def test_identify_waits_for_the_helpers_blinking_line(app, client, dock, monkeypatch):
    from app.services.drives import get_backend
    be = get_backend(app)
    monkeypatch.setattr(be, "identify_process", _ready_proc("echo blinking; " + FAKE_BLINK))
    t0 = time.monotonic()
    assert client.post("/api/identify", json={"device_key": "blankssd"}, headers=J).status_code == 200
    assert time.monotonic() - t0 < 1.2, "no fixed wait once the helper said 'blinking'"
    identify.stop_identify()

    # A helper that never gets past its checks (stuck lock) is refused, stopped and reaped.
    monkeypatch.setattr(identify, "READY_TIMEOUT_SECONDS", 0.5)
    made = []
    mk = _ready_proc(FAKE_BLINK)
    monkeypatch.setattr(be, "identify_process", lambda *a: made.append(mk(*a)) or made[-1])
    r = client.post("/api/identify", json={"device_key": "blankssd"}, headers=J)
    assert r.status_code == 409 and "did not start blinking in time" in r.get_json()["error"]
    assert made[0].returncode is not None and identify.status() is None


@pytest.mark.parametrize("how", ["stop_button", "job", "mount"])
def test_identify_stop_during_the_start_check_is_not_lost(app, client, dock, monkeypatch, how):
    """Finding: a stop that came while the helper was still being checked did nothing."""
    from app.services.drives import get_backend
    a, _b = dock
    jobs.register_handler("test.noop", lambda ctx, **kw: "nothing")
    monkeypatch.setattr(get_backend(app), "identify_process", _fake_proc(FAKE_BLINK))
    made = {}
    real_wait = identify._wait_ready

    def wait_and_interfere(proc):
        made["proc"] = proc
        assert identify.status()["starting"] is True
        if how == "stop_button":
            identify.stop_identify()
        elif how == "job":
            job = jobs.submit("scrub", "test.noop", drive_id=a.id, params={}, dedupe=False)
            jobs.run_job_now(app, job.id)
        else:
            with drive_manager.mounted(app, a):
                pass
        real_wait(proc)
    monkeypatch.setattr(identify, "_wait_ready", wait_and_interfere)
    r = client.post("/api/identify", json={"drive_id": a.id}, headers=J)
    assert r.status_code == 409 and "stopped before it started" in r.get_json()["error"]
    assert identify.status() is None
    assert made["proc"].returncode is not None, "the helper was stopped and reaped"


def test_identify_rechecks_busy_after_the_helper_started(app, client, dock, monkeypatch):
    from app.services.drives import get_backend
    a, _b = dock
    monkeypatch.setattr(get_backend(app), "identify_process", _fake_proc(FAKE_BLINK))
    real_wait = identify._wait_ready

    def wait_and_queue(proc):
        db.session.add(Job(kind="sync", handler="sync.run_sync", drive_id=a.id, status="queued"))
        db.session.commit()
        real_wait(proc)
    monkeypatch.setattr(identify, "_wait_ready", wait_and_queue)
    r = client.post("/api/identify", json={"drive_id": a.id}, headers=J)
    assert r.status_code == 409 and "waiting for a sync" in r.get_json()["error"]
    assert identify.status() is None


def test_identify_poll_stops_for_an_initialize_job(app, client, dock):
    assert client.post("/api/identify", json={"device_key": "blankssd"}, headers=J).status_code == 200
    db.session.add(Job(kind="initialize", handler="drive_manager.run_initialize", status="queued",
                       params='{"device_key": "blankssd", "name": "Green-3"}'))
    db.session.commit()
    drive_manager.poll(app)
    assert identify.status() is None


def test_identify_rate_limit_and_event_dedupe(app, client, dock, monkeypatch):
    monkeypatch.setattr(identify, "MIN_START_INTERVAL", 2.0)
    assert client.post("/api/identify", json={"device_key": "blankssd"}, headers=J).status_code == 200
    r = client.post("/api/identify", json={"device_key": "red"}, headers=J)
    assert r.status_code == 429 and "a moment ago" in r.get_json()["error"]
    assert identify.status()["device_key"] == "blankssd", "the running blink is untouched"
    # While one start is still in its check, another is refused at once.
    monkeypatch.setattr(identify, "MIN_START_INTERVAL", 0.0)
    identify._state["starting"] = True
    r = client.post("/api/identify", json={"device_key": "red"}, headers=J)
    assert r.status_code == 429
    identify._state["starting"] = False
    assert client.post("/api/identify", json={"device_key": "red"}, headers=J).status_code == 200
    assert Event.query.filter_by(code="DRIVE_IDENTIFY").count() == 1, "at most one stored event a minute"


def test_identify_late_failure_is_shown(app, client, dock, monkeypatch):
    from app.services.drives import get_backend
    monkeypatch.setattr(get_backend(app), "identify_process", _ready_proc(
        "echo blinking; sleep 0.3; echo '321backup-helper: identify: cannot read /dev/sdz (dd exit 1)' >&2; exit 1"))
    assert client.post("/api/identify", json={"device_key": "blankssd"}, headers=J).status_code == 200
    time.sleep(0.8)
    st = client.get("/api/status").get_json()
    assert st["identify"] is None
    assert "stopped blinking early" in st["identify_error"] and "cannot read" in st["identify_error"]
    assert Event.query.filter_by(code="DRIVE_IDENTIFY_FAILED").one().level == "WARNING"
    # A new blink clears it.
    monkeypatch.setattr(get_backend(app), "identify_process", lambda *a: None)
    assert client.post("/api/identify", json={"device_key": "blankssd"}, headers=J).status_code == 200
    assert client.get("/api/status").get_json()["identify_error"] is None


def test_take_waits_for_a_busy_up_to_date_drive(app, client, dock):
    """Finding: 'No drive holds headset's newest night' while a busy drive did."""
    a, b = dock
    _source(D2, D3)
    _nights(a, D2, D3)
    _nights(b, D2)
    db.session.add(Job(kind="scrub", handler="scrub.run_scrub", drive_id=a.id, status="running",
                       started_at=datetime.utcnow()))
    db.session.commit()
    r = client.get("/api/take-suggestion").get_json()
    assert r["wait_for"]["name"] == "Blue-1"
    assert r["reason"].startswith("Wait for Blue-1 if you can: it holds headset's newest night (2026-12-01)")
    assert "No drive holds" not in r["reason"]
    assert r["drive"]["name"] == "Red-2" and not r["drive"]["up_to_date"]


def test_take_skips_a_drive_that_was_just_plugged_in(app, client, dock):
    a, b = dock
    _source(D3)
    _nights(a, D3)
    _nights(b, D3)
    _in_dock_since(b, 100)
    apply_settings(app, {"SYNC_ON_INSERT": "true", "INSERT_SETTLE_SECONDS": "30"})
    drive = db.session.get(Drive, a.id)
    drive.inserted_at = datetime.utcnow() - timedelta(seconds=5)
    db.session.commit()
    r = client.get("/api/take-suggestion").get_json()
    assert r["drive"]["name"] == "Red-2"
    assert "just put in the dock" in r["others"][0]["reason"]


def test_take_warns_when_no_other_drive_can_take_the_copy(app, client, dock):
    a, b = dock
    _source(D3)
    _nights(a, D3)
    _nights(b, D3)
    db.session.get(Drive, b.id).fsck_problem = "e2fsck exit 4"
    db.session.commit()
    r = client.get("/api/take-suggestion").get_json()
    assert r["drive"]["name"] == "Blue-1" and r["present"] == 2
    assert any("only drive in the dock that can take tonight's copy" in w for w in r["warnings"])


def test_take_does_not_claim_longest_without_insert_times(app, client, dock):
    a, b = dock
    _source(D3)
    _nights(a, D3)
    _nights(b, D3)
    for d in (a, b):
        db.session.get(Drive, d.id).inserted_at = None
    db.session.commit()
    r = client.get("/api/take-suggestion").get_json()
    assert r["drive"]["name"] == "Blue-1" and "longest" not in r["reason"]
