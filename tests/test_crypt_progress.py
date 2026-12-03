"""Progress of encrypt / new master key, and the USB link speed (0.5.0)."""
import json
import os

from app import db
from app.models import Drive, Job, JobLog
from app.services import alerts, drive_keys, drive_manager, terminal_view
from app.services.drives import get_backend
from app.services.drives.base import DeviceInfo, parse_crypt_progress
from app.services.drives.linux import LinuxBackend
from conftest import job_log
from test_sweep_keys import run_queued, setup_keys


def _line(done, total, speed=100_000_000, eta_ms=60_000):
    return json.dumps({"device": "/dev/sdb1", "device_bytes": str(done), "device_size": str(total),
                       "speed": str(speed), "eta_ms": str(eta_ms), "time_ms": "1000"})


# ── parsing ──────────────────────────────────────────────────────────────

def test_parse_progress_takes_the_newest_line():
    text = '{"phase":"check"}\n{"phase":"shrink"}\n' + _line(10, 100) + "\n" + _line(53, 100, eta_ms=4_200_000) + "\n"
    p = parse_crypt_progress(text)
    assert p == {"phase": "crypt", "done_bytes": 53, "total_bytes": 100, "speed": 100_000_000, "eta_s": 4200}
    assert parse_crypt_progress('{"phase":"shrink"}\n')["phase"] == "shrink"
    assert parse_crypt_progress(_line(5, 100) + '\n{"phase":"keys"}\n')["phase"] == "keys"


def test_parse_progress_ignores_junk():
    assert parse_crypt_progress("") is None
    assert parse_crypt_progress("not json\n{broken\n[1,2]\n") is None
    assert parse_crypt_progress(_line(5, 0)) is None                     # no size: unusable
    p = parse_crypt_progress(_line(5, 100) + "\n{trunc")                 # half-written last line
    assert p["done_bytes"] == 5
    assert parse_crypt_progress(_line(500, 100))["done_bytes"] == 100    # never over 100%


def test_progress_text():
    p = {"phase": "crypt", "done_bytes": 175 * 10**9, "total_bytes": 500 * 10**9, "speed": 98 * 10**6,
         "eta_s": 4200}
    assert drive_keys.progress_text(p) == "35% · 175 of 500 GB · 98 MB/s · about 1 h 10 min left"
    assert "shrinking" in drive_keys.progress_text({"phase": "shrink"})
    assert drive_keys.fmt_duration_short(30) == "under a minute"
    assert drive_keys.fmt_duration_short(600) == "10 min"


def test_linux_backend_reads_the_helper_progress_file(tmp_path, monkeypatch):
    from app.services.drives import linux
    monkeypatch.setattr(linux, "PROGRESS_DIR", str(tmp_path))
    dev = DeviceInfo(key="s", dev_path="/dev/sdb", part_path="/dev/sdb1", serial="s", model="m",
                     size_bytes=1, fs_type="crypto_LUKS", fs_label="321B-Blue-1", fs_uuid=None,
                     mountpoint=None, bay=None)
    b = LinuxBackend.__new__(LinuxBackend)
    assert b.crypt_progress(dev) is None                                   # no file yet
    (tmp_path / "sdb1.json").write_text("x" * 10000 + "\n" + _line(1, 4) + "\n")
    assert b.crypt_progress(dev)["done_bytes"] == 1


def test_a_stale_progress_file_from_an_earlier_run_is_ignored(app):
    class Ctx:
        job_id = 1
        calls = []

        def cancel_requested(self):
            return False

        def progress(self, pct):
            self.calls.append(pct)

        def status(self, text):
            self.calls.append(text)

        def info(self, text):
            self.calls.append(text)

    class Backend:
        def __init__(self, mtime):
            self.mtime = mtime

        def crypt_progress(self, dev):
            return {"phase": "crypt", "done_bytes": 80, "total_bytes": 100, "speed": None, "eta_s": None,
                    "mtime": self.mtime}
    import time as _t
    ctx = Ctx()
    drive_keys._CryptProgress(ctx, Backend(_t.time() - 3600), None, "encrypting")()
    assert ctx.calls == []
    drive_keys._CryptProgress(ctx, Backend(_t.time()), None, "encrypting")()
    assert ctx.calls and ctx.calls[0] == 80


# ── the job reports it ───────────────────────────────────────────────────

def test_encrypt_job_shows_progress_and_time_left(app, client, initialized_drive, monkeypatch):
    d = initialized_drive("Blue-1")                      # plaintext: no keys yet
    drive_manager.poll(app)
    setup_keys(app, client)
    seen = []
    orig_status = drive_keys._CryptProgress.tick

    def tick(self):
        orig_status(self)
        job = db.session.get(Job, self.ctx.job_id)
        seen.append((job.progress, job.summary))
    monkeypatch.setattr(drive_keys._CryptProgress, "tick", tick)
    assert client.post(f"/api/drives/{d.id}/encrypt", json={}).status_code == 202
    (job,) = [j for j in run_queued(app) if j.kind == "encrypt"]
    assert job.status == "ok", job_log(job)
    assert seen and seen[0][0] == 50
    assert seen[0][1].startswith("encrypting: 50% ·") and "MB/s" in seen[0][1] and "left" in seen[0][1]
    assert any("encrypting: 50%" in ln.message for ln in JobLog.query.filter_by(job_id=job.id))
    assert not os.path.exists(os.path.join(app.config["SIM_DRIVE_ROOT"], "blue-1", "crypt_progress.json"))
    assert job.summary and "%" not in job.summary.split(":")[0]          # replaced by the result


def test_progress_reader_failure_never_breaks_cancel(app, client, initialized_drive, monkeypatch):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    backend = get_backend(app)

    def boom(dev):
        raise RuntimeError("unreadable")
    monkeypatch.setattr(backend, "crypt_progress", boom)
    client.post(f"/api/drives/{d.id}/rekey", json={"confirm": "Blue-1"})
    (job,) = run_queued(app)
    assert job.status == "ok", job_log(job)


def test_ssh_readout_shows_time_left():
    assert terminal_view._time_left("encrypting: 35% · 175 of 500 GB · 98 MB/s · about 1 h 10 min left") \
        == "1 h 10 min left"
    assert terminal_view._time_left("encrypting: checking the filesystem") is None
    assert terminal_view._time_left(None) is None


# ── USB link speed ───────────────────────────────────────────────────────

def test_usb_speed_found_in_sysfs(tmp_path):
    root = tmp_path / "devices"
    usbdev = root / "pci0000:00" / "usb2" / "2-1"
    disk = usbdev / "2-1:1.0" / "host0" / "target0:0:0" / "0:0:0:0" / "block" / "sdb"
    disk.mkdir(parents=True)
    (usbdev / "speed").write_text("480\n")
    (root / "pci0000:00" / "usb2" / "speed").write_text("5000\n")     # the root hub: never reached
    block = tmp_path / "block"
    block.mkdir()
    os.symlink(disk, block / "sdb")
    assert LinuxBackend._usb_speed("sdb", str(block), str(root)) == 480
    assert LinuxBackend._usb_speed("sdc", str(block), str(root)) is None
    assert LinuxBackend._usb_speed("../x", str(block), str(root)) is None


def test_slow_dock_raises_a_warning_not_down(app, initialized_drive):
    initialized_drive("Blue-1")
    with open(os.path.join(app.config["SIM_DRIVE_ROOT"], "blue-1", "usb_speed"), "w") as f:
        f.write("480")
    drive_manager.poll(app)
    dev = next(x for x in drive_manager.current_devices() if x["key"] == "blue-1")
    assert dev["link_mbps"] == 480
    slow = [a for a in alerts.collect(app) if "USB 2" in a.short]
    assert len(slow) == 1 and not slow[0].down and "Blue-1" in slow[0].message
    with open(os.path.join(app.config["SIM_DRIVE_ROOT"], "blue-1", "usb_speed"), "w") as f:
        f.write("5000")
    drive_manager.poll(app)
    assert not [a for a in alerts.collect(app) if "USB 2" in a.short]


def test_usb2_stick_outside_the_dock_raises_no_alert(app, sim_drive, monkeypatch):
    sim_drive("stick", usb_speed="480", fstype="vfat")          # a foreign USB 2 stick
    drive_manager.poll(app)
    assert any(x["key"] == "stick" and x["link_mbps"] == 480 for x in drive_manager.current_devices())
    assert not [a for a in alerts.collect(app) if "USB 2" in a.short]

