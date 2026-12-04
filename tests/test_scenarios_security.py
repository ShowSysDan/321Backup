"""Scenario tests E: nothing an unauthenticated LAN client can send runs a program,
writes or deletes files, erases a disk or silently moves monitoring (the syslog and Kuma
destinations are editable since 0.6.0, and every move is logged to the old destination). Plus the linux backend
and the privileged helper, exercised with fake lsblk/udevadm (no real disks)."""
import pathlib
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import db
from app.models import AppSetting, Event
from app.services import kuma, pgtools, settings_service
from app.services.drives.base import DeviceInfo, DriveError
from app.services.drives.linux import LinuxBackend, parse_fsck_output, serial_arg
from conftest import ROOT, TODAY, apply_settings, run_job

LOCKED = {
    "PG_BIN_DIR": "/tmp/evil-bin",
    "DRIVE_BACKEND": "linux",       # tests run on sim; any change is refused
    "SIM_DRIVE_ROOT": "/tmp/victim",
    "SOURCE_ROOT": "/",
    "MOUNT_ROOT": "/",
    "DRIVE_TRANSPORTS": "usb,sata,nvme",
    "DRIVE_EXCLUDE": "sdb",
    "HOLD_FLAG_PATH": "/tmp/marker",
    "REFRESH_LOG": "/etc/passwd",
    "LOCAL_PG_USER": "postgres",
    "DRIVE_ALLOWED_MODELS": "*",
}


@pytest.mark.parametrize("key,value", sorted(LOCKED.items()))
def test_dangerous_settings_cannot_be_changed_over_http(app, client, key, value):
    before = app.config.get(key)
    r = client.put("/api/settings", json={key: value})
    assert r.status_code == 400, r.get_json()
    assert "can only be changed in" in r.get_json()["error_keys"][key]
    assert app.config.get(key) == before
    ev = Event.query.filter_by(code="SETTINGS_REFUSED").one()
    assert ev.level == "WARNING" and "127.0.0.1" in ev.message


def test_alert_destinations_are_editable_and_the_move_is_logged_first(app, client):
    app.config["KUMA_PUSH_URL"] = ""
    r = client.put("/api/settings", json={"KUMA_PUSH_URL": "http://kuma:3001/api/push/SeCrEtTok",
                                         "SYSLOG_HOST": "203.0.113.9", "SYSLOG_PORT": "1514"})
    assert r.status_code == 200, r.get_json()
    assert app.config["KUMA_PUSH_URL"].endswith("SeCrEtTok")
    assert app.config["SYSLOG_HOST"] == "203.0.113.9" and app.config["SYSLOG_PORT"] == 1514
    assert db.session.get(AppSetting, "KUMA_PUSH_URL").value.endswith("SeCrEtTok")
    ev = Event.query.filter_by(code="ALERT_DESTINATION_CHANGED").one()
    assert ev.level == "WARNING" and "127.0.0.1" in ev.message
    assert "http://kuma:3001/" in ev.message and "SeCrEtTok" not in ev.message
    assert "203.0.113.9" in ev.message
    # logged before the change took effect: the change event comes first
    codes = [e.code for e in Event.query.order_by(Event.id).all()]
    assert codes.index("ALERT_DESTINATION_CHANGED") < codes.index("SETTINGS_CHANGED")
    rows = {s["key"]: s for s in client.get("/api/settings").get_json()}
    assert not rows["KUMA_PUSH_URL"]["locked"] and rows["KUMA_PUSH_URL"]["value"] == "***"
    # an unchanged save logs nothing new
    client.put("/api/settings", json={"SYSLOG_HOST": "203.0.113.9"})
    assert Event.query.filter_by(code="ALERT_DESTINATION_CHANGED").count() == 1
    # non-http URLs are still refused
    assert client.put("/api/settings", json={"KUMA_PUSH_URL": "file:///etc/passwd"}).status_code == 400


def test_alert_destinations_carry_over_from_env_once(app, monkeypatch):
    db.session.query(AppSetting).filter(AppSetting.key.in_(
        list(settings_service.MOVED_FROM_ENV) + [settings_service._MOVED_MARKER])).delete()
    # a stale row from a version before these keys were locked, and no .env value
    db.session.add(AppSetting(key="SYSLOG_HOST", value="198.51.100.1", value_type="string"))
    db.session.commit()
    monkeypatch.setitem(app.config, "SEED_FROM_ENV", True)
    monkeypatch.setenv("KUMA_PUSH_URL", "http://kuma:3001/api/push/FromEnv")
    monkeypatch.setenv("SYSLOG_PORT", "2514")
    monkeypatch.delenv("SYSLOG_HOST", raising=False)
    settings_service.load_into_app(app)
    assert app.config["KUMA_PUSH_URL"] == "http://kuma:3001/api/push/FromEnv"
    assert app.config["SYSLOG_PORT"] == 2514
    assert app.config["SYSLOG_HOST"] == settings_service.SCHEMA_MAP["SYSLOG_HOST"]["default"]
    # from now on the database (the Settings page) wins over .env
    settings_service.update_setting(app, "KUMA_PUSH_URL", "http://kuma2:3001/api/push/Ui", apply=False)
    settings_service.load_into_app(app)
    assert app.config["KUMA_PUSH_URL"] == "http://kuma2:3001/api/push/Ui"
    assert not app.config.get("STALE_LOCKED_SETTINGS")


def test_settings_page_shows_locked_settings_read_only(app, client):
    rows = {s["key"]: s for s in client.get("/api/settings").get_json()}
    assert rows["PG_BIN_DIR"]["locked"] and rows["PG_BIN_DIR"]["source"] == ".env"
    assert not rows["RESERVE_PERCENT"]["locked"]
    page = client.get("/settings").get_data(as_text=True)
    assert 'id="field-PG_BIN_DIR" readonly disabled' in page
    # editable settings still work, and the change is logged with the client address
    r = client.put("/api/settings", json={"RESERVE_PERCENT": "15", "PG_BIN_DIR": app.config["PG_BIN_DIR"]})
    assert r.status_code == 200 and r.get_json()["updated"] == ["RESERVE_PERCENT"]
    assert "from 127.0.0.1" in Event.query.filter_by(code="SETTINGS_CHANGED").one().message


def test_locked_values_come_from_the_environment_not_the_database(app, monkeypatch):
    db.session.add(AppSetting(key="PG_BIN_DIR", value="/tmp/evil-bin", value_type="path"))
    db.session.commit()
    monkeypatch.setenv("SOURCE_ROOT", "/srv/dumps")
    monkeypatch.delenv("PG_BIN_DIR", raising=False)
    settings_service.load_into_app(app)
    assert app.config["PG_BIN_DIR"] == "/usr/lib/postgresql/17/bin"
    assert app.config["SOURCE_ROOT"] == "/srv/dumps"
    assert app.config["STALE_LOCKED_SETTINGS"] == ["PG_BIN_DIR"]
    assert Event.query.filter_by(code="SETTINGS_MOVED_TO_ENV").count() == 1


def test_sim_backend_is_refused_in_production(app):
    app.config.update(PRODUCTION=True, DRIVE_BACKEND="sim", ALLOW_SIM_BACKEND=False)
    settings_service._enforce_backend_policy(app)
    assert app.config["DRIVE_BACKEND"] == "linux"
    app.config.update(DRIVE_BACKEND="sim", ALLOW_SIM_BACKEND=True)
    settings_service._enforce_backend_policy(app)
    assert app.config["DRIVE_BACKEND"] == "sim"


def test_transports_other_than_usb_are_rejected():
    ok, _, msg = settings_service.validate("DRIVE_TRANSPORTS", "usb,sata")
    assert not ok and "only 'usb'" in msg
    assert settings_service.validate("DRIVE_TRANSPORTS", "USB")[:2] == (True, "usb")


def test_writable_pg_bin_dir_is_refused(app, tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    tool = d / "pg_restore"
    tool.write_text("#!/bin/sh\necho pwned\n")
    tool.chmod(0o755)
    d.chmod(0o777)
    app.config["PG_BIN_DIR"] = str(d)
    with pytest.raises(pgtools.PgToolError, match="writable by other users"):
        pgtools.bin(app, "pg_restore")


def test_request_body_size_is_limited(client):
    r = client.put("/api/settings", data=json.dumps({"RESERVE_PERCENT": "x" * 100_000}),
                   content_type="application/json")
    assert r.status_code == 413


def test_explorer_refuses_when_its_slots_are_taken(app, client):
    from app.routes import explore_api
    taken = []
    while explore_api._slots.acquire(blocking=False):
        taken.append(1)
    try:
        r = client.get(f"/api/explore/toc?night={TODAY.isoformat()}&db=wikijs")
        assert r.status_code == 429
    finally:
        for _ in taken:
            explore_api._slots.release()


@pytest.fixture
def http_server():
    state = {"code": 403, "body": b"INTERNAL-ONLY-BODY", "location": None, "hits": 0}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            state["hits"] += 1
            self.send_response(state["code"])
            if state["location"]:
                self.send_header("Location", state["location"])
            self.end_headers()
            self.wfile.write(state["body"])

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{srv.server_port}/api/push/t"
    try:
        yield state
    finally:
        srv.shutdown()
        srv.server_close()


def test_kuma_push_never_echoes_bodies_or_follows_redirects(app, http_server):
    apply_settings(app, {"KUMA_PUSH_URL": http_server["url"]})
    ok, detail = kuma.push(app, "up", "x")
    assert not ok and detail == "HTTP 403" and "INTERNAL" not in detail
    http_server.update(code=302, location=http_server["url"] + "-elsewhere", body=b"")
    ok, detail = kuma.push(app, "up", "x")
    assert not ok and "302" in detail and http_server["hits"] == 2, "the redirect is not followed"


def test_dev_server_defaults_are_safe(monkeypatch):
    import importlib
    import config as cfg
    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    importlib.reload(cfg)
    assert cfg.DevelopmentConfig.DEBUG is False
    assert '"FLASK_HOST", "127.0.0.1"' in pathlib.Path(os.path.join(ROOT, "run.py")).read_text()


def test_tampered_drive_copy_is_not_restored(app, nights, initialized_drive):
    """TRUST-1: a drive whose files AND checksums were changed consistently (it left the
    building) does not match what 321Backup recorded, so nothing from it is restored."""
    from app.services import integrity, jobs
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    job = jobs.submit("sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id}, dedupe=False)
    jobs.run_job_now(app, job.id)
    nd = os.path.join(app.config["SIM_DRIVE_ROOT"], "blue-1", "fs", "321backup", "nights", TODAY.isoformat())
    with open(os.path.join(nd, "globals.sql"), "a") as fh:
        fh.write("\nCOPY (SELECT 1) TO PROGRAM 'touch /tmp/pwned';\n")
    integrity.write_sums(nd)
    job = run_job(app, "restore", "restore.run_restore",
                  params={"source": "drive", "night": TODAY.isoformat(), "drive_id": d.id,
                          "databases": None, "mode": "suffix", "include_globals": True, "hold": False})
    assert job.status == "failed" and "is not restored" in job.summary


# ── Linux backend with recorded lsblk output ─────────────────────────────

def _disk(name, tran="usb", size=500107862016, serial="S5SVNG0R", model="PSSD T7", children=None, **kw):
    d = {"name": name, "path": f"/dev/{name}", "serial": serial, "vendor": "Samsung", "model": model,
         "size": size, "tran": tran, "type": "disk", "fstype": None, "label": None, "uuid": None,
         "mountpoints": [None], "hotplug": True, "children": children or []}
    d.update(kw)
    return d


def _part(name, label="321B-Blue-1", uuid="c0ffee00-0000-4000-8000-000000000001", mps=(None,)):
    return {"name": name, "path": f"/dev/{name}", "type": "part", "fstype": "ext4", "label": label,
            "uuid": uuid, "mountpoints": list(mps)}


def test_linux_listing_filters_system_disks_and_bad_settings():
    be = LinuxBackend(mount_root="/", transports=("usb", "sata"), exclude=(), helper="/bin/false", owner="backup321")
    assert be.mount_root == "/mnt/321backup" and be.transports == {"usb"}, "unsafe settings are ignored"
    devs = be.devices_from_lsblk([
        _disk("sda", tran="sata", children=[_part("sda1", label=None, mps=["/"])]),
        _disk("sdb", children=[_part("sdb1")]),
        _disk("sdc", children=[_part("sdc1", label="DATA", mps=["/media/x", "/srv/y"])]),   # mounted elsewhere
        _disk("sdd", size=0),                                                                # empty card slot
        _disk("sde", children=[_part("sde1", mps=[None, "/home"])]),                         # 2nd mountpoint
    ], by_path={"sdb": ["pci-0000:00:14.0-usb-0:2.1:1.0-scsi-0:0:0:0"]},
       by_id={"sdb": ["wwn-0x5002538", "usb-Samsung_PSSD_T7_S5SVNG0R-0:0"]})
    assert [d.dev_path for d in devs] == ["/dev/sdb"]
    d = devs[0]
    assert d.part_path == "/dev/sdb1" and d.is_321 and d.vendor == "Samsung"
    assert d.by_id == "usb-Samsung_PSSD_T7_S5SVNG0R-0:0" and d.bay == "usb 2.1"


def test_linux_init_argv_binds_identity():
    be = LinuxBackend(helper="/bin/false", owner="backup321")
    dev = DeviceInfo(key="x", dev_path="/dev/sdb", part_path=None, serial="AB 12/34", model="m", size_bytes=1000,
                     fs_type=None, fs_label=None, fs_uuid=None, mountpoint=None, bay=None,
                     by_id="usb-Samsung_PSSD_T7_AB-0:0")
    assert be.init_argv(dev, "Blue-1") == ["init", "/dev/disk/by-id/usb-Samsung_PSSD_T7_AB-0:0", "Blue-1",
                                           "backup321", "AB_12_34", "1000"]
    assert be.init_argv(dev, "Blue-1", erase_foreign=True)[-1] == "erase-foreign"
    dev.by_id = None
    assert be.init_argv(dev, "Blue-1")[1] == "/dev/sdb"
    dev.size_bytes = 0
    with pytest.raises(DriveError):
        be.init_argv(dev, "Blue-1")
    assert serial_arg("") == "-" and serial_arg("  S5SV  ") == "S5SV" and len(serial_arg("x" * 100)) == 64


def test_linux_probe_and_fsck_go_through_the_helper(monkeypatch):
    be = LinuxBackend(helper="/bin/false", owner="backup321")
    calls = []
    marker = {"uuid": "6f1c1f9e-8a3a-4d6e-9a53-0d4a8c1d1e11", "name": "Blue-1", "format": 2}
    out = {"probe": json.dumps(marker) + "\n", "fsck": "321B-Blue-1: clean, 11/1000 files\ne2fsck-exit=0\n"}
    monkeypatch.setattr(be, "_helper", lambda *a, **k: calls.append(a) or out[a[0]])
    monkeypatch.setattr(be, "_live_mountpoints", lambda dev: [])
    dev = DeviceInfo(key="x", dev_path="/dev/sdb", part_path="/dev/sdb1", serial="S", model="m", size_bytes=1,
                     fs_type="ext4", fs_label="321B-Blue-1", fs_uuid="u", mountpoint=None, bay=None)
    assert be.probe_marker(dev)["name"] == "Blue-1"
    assert be.fsck(dev) == (0, "321B-Blue-1: clean, 11/1000 files")
    assert calls == [("probe", "/dev/sdb1"), ("fsck", "/dev/sdb1")]
    assert parse_fsck_output("x\ne2fsck-exit=4\n")[0] == 4
    with pytest.raises(DriveError):
        parse_fsck_output("garbage")


# ── The privileged helper itself, with fake tools ────────────────────────

@pytest.fixture
def helper(tmp_path):
    """A copy of deploy/321backup-helper whose PATH starts with fake lsblk/udevadm/logger
    and whose config / lock live in tmp_path. Nothing here touches a real disk."""
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "lsblk").write_text("""#!/bin/bash
case "$*" in
  *"-dno TRAN"*) echo "${FAKE_TRAN:-usb}" ;;
  *"-dno VENDOR"*) echo "${FAKE_VENDOR:-Samsung}" ;;
  *"-dno MODEL"*) echo "${FAKE_MODEL:-PSSD T7}" ;;
  *) exit 0 ;;
esac
""")
    (fake / "logger").write_text("#!/bin/sh\nexit 0\n")
    (fake / "udevadm").write_text("#!/bin/sh\necho ID_VENDOR_ID=04e8\necho ID_MODEL_ID=4001\n")
    for t in ("wipefs", "sgdisk", "mkfs.ext4", "parted"):
        (fake / t).write_text(f"#!/bin/sh\necho {t} >> {tmp_path}/destructive\nexit 0\n")
    for f in fake.iterdir():
        f.chmod(0o755)
    conf = tmp_path / "helper.conf"
    src = pathlib.Path(os.path.join(ROOT, "deploy", "321backup-helper")).read_text()
    src = src.replace("export PATH=/usr/local/sbin", f"export PATH={fake}:/usr/local/sbin", 1)
    src = src.replace("readonly CONF=/etc/321backup/helper.conf", f"readonly CONF={conf}", 1)
    src = src.replace("readonly LOCK_FILE=/run/321backup-helper.lock", f"readonly LOCK_FILE={tmp_path}/lock", 1)
    script = tmp_path / "helper"
    script.write_text(src)
    script.chmod(0o755)

    def run(*args, env=None, conf_text=None, conf_mode=0o644):
        if conf_text is not None:
            conf.write_text(conf_text)
            conf.chmod(conf_mode)
        e = dict(os.environ, **(env or {}))
        return subprocess.run(["bash", str(script), *args], capture_output=True, text=True, env=e, timeout=30)
    run.destructive = tmp_path / "destructive"
    return run


def test_helper_syntax():
    subprocess.run(["bash", "-n", os.path.join(ROOT, "deploy", "321backup-helper")], check=True)


def test_helper_dock_pin(helper):
    assert helper("check-pin", "sdz").returncode == 0
    r = helper("check-pin", "sdz", env={"FAKE_TRAN": "sata"})
    assert r.returncode == 1 and "not a USB disk" in r.stderr
    assert helper("check-pin", "sdz", conf_text="DRIVE_ALLOWED_MODELS=Samsung*T7*\n").returncode == 0
    r = helper("check-pin", "sdz", conf_text="DRIVE_ALLOWED_MODELS=Kingston*\n")
    assert r.returncode == 1 and "not an allowed dock model" in r.stderr
    assert helper("check-pin", "sdz", conf_text="DRIVE_ALLOWED_USB_IDS=04e8:4001\n").returncode == 0
    r = helper("check-pin", "sdz", conf_text="DRIVE_ALLOWED_USB_IDS=174c:55aa\n")
    assert r.returncode == 1 and "not the pinned dock" in r.stderr
    r = helper("check-pin", "sdz", conf_text="DRIVE_ALLOWED_PATHS=pci-0000:00:14.0-usb-0:2.*\n")
    assert r.returncode == 1 and "not on an allowed dock port" in r.stderr
    r = helper("check-pin", "sdz", conf_text="DRIVE_ALLOWED_MODELS=*\n", conf_mode=0o666)
    assert r.returncode == 1 and "must not be writable" in r.stderr


@pytest.mark.parametrize("args", [
    ("init", "/dev/sdz", "Evil", "root"),                                  # old 3-argument form
    ("init", "/dev/sdz", "Evil", "root", "SER", "abc"),                    # bad size
    ("init", "/dev/sdz", "Evil", "root", "S E R", "1000"),                 # bad serial
    ("init", "/dev/sdz", "Evil", "root", "SER", "1000", "--force"),        # unknown option
    ("init", "/dev/disk/by-id/../../sda", "Evil", "root", "SER", "1000"),  # path tricks
    ("mount", "/dev/sdz1", "/mnt/321backup/../../etc"),
    ("fsck", "/dev/sda; reboot"),
])
def test_helper_refuses_bad_arguments(helper, args):
    r = helper(*args)
    assert r.returncode != 0
    assert not helper.destructive.exists(), "nothing destructive ran"
