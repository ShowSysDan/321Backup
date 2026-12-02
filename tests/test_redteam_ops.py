"""Regression tests for the final red-team operations findings (OPS-1 … OPS-13)."""
import errno
import http.server
import os
import pathlib
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta

import pytest

from app import db
from app.models import Drive, DriveNight, Event, Job, SourceNight
from app.services import alerts, drive_manager, integrity, jobs, kuma, settings_service, source, watchdog
from app.services import sync as sync_mod
from app.services import syslog_service
from app.services.drives import get_backend
from app.services.drives.base import DriveError
from conftest import TODAY, apply_settings, job_log, run_job

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def sync(app, drive, trigger="manual"):
    job = jobs.submit("sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id},
                      trigger=trigger, dedupe=False)
    jobs.run_job_now(app, job.id)
    db.session.expire_all()
    return db.session.get(Job, job.id)


def sim_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key)


def nights_dir(app, key="blue-1"):
    return os.path.join(sim_dir(app, key), "fs", "321backup", "nights")


# ── OPS-1: crash or pull during a prune ──────────────────────────────────

def test_ops1_repair_finishes_a_half_done_prune(app, nights, initialized_drive):
    days = nights.days(3)
    drive = initialized_drive("Blue-1")
    assert sync(app, drive).status == "ok"
    oldest = days[0]
    # The job was killed after deleting the first file of the oldest night.
    drive_manager.mark_nights_touched(drive.id, [oldest], True, intent="delete")
    os.remove(os.path.join(nights_dir(app), oldest.isoformat(), "globals.sql"))
    db.session.expire_all()
    assert db.session.get(Drive, drive.id).repair_night_intents == {oldest.isoformat(): "delete"}
    j = run_job(app, "repair", "repair.run_repair", drive_id=drive.id, params={"drive_id": drive.id})
    assert j.status in ("ok", "warning"), job_log(j)
    assert "finished deleting" in job_log(j)
    assert not os.path.exists(os.path.join(nights_dir(app), oldest.isoformat()))
    assert DriveNight.query.filter_by(drive_id=drive.id, night=oldest).first() is None
    assert DriveNight.query.filter_by(status="corrupt").count() == 0, "nothing is left marked corrupt"
    d = db.session.get(Drive, drive.id)
    assert d.repair_nights is None
    assert "damaged by the early removal" not in job_log(j)


def test_ops1_legacy_repair_list_still_means_write(app):
    from app.models import parse_repair_nights
    assert parse_repair_nights('["2026-12-01"]') == {"2026-12-01": "write"}
    assert parse_repair_nights('{"2026-12-01": "delete"}') == {"2026-12-01": "delete"}
    assert parse_repair_nights("garbage") == {}


def test_ops1_old_corrupt_copy_is_pruned_before_a_good_night(app, nights, initialized_drive, sim_drive):
    days = nights.days(3, end=TODAY - timedelta(days=1), pad_bytes=400_000)
    drive = initialized_drive("Blue-1", size_bytes=64 * 1024 ** 2)
    assert sync(app, drive).status == "ok"
    per_night = sync_mod.tree_bytes(os.path.join(nights_dir(app), days[0].isoformat()))
    nights.add(TODAY, pad_bytes=400_000)
    source.scan(app)
    db.session.commit()
    need = sync_mod.estimate_need(SourceNight.query.filter_by(night=TODAY).one())
    # Room for exactly 2 old nights plus the new one (10% reserve): one night must go.
    cap = int((2.5 * per_night + need) / 0.9)
    with open(os.path.join(sim_dir(app), "size_bytes"), "w") as fh:
        fh.write(str(cap))
    # The oldest night was left half deleted (marked corrupt) and headset still has it.
    with open(os.path.join(nights_dir(app), days[0].isoformat(), "globals.sql"), "ab") as fh:
        fh.write(b"-- damaged\n")
    DriveNight.query.filter_by(drive_id=drive.id, night=days[0]).update({"status": "corrupt"})
    db.session.commit()
    j = sync(app, drive, trigger="schedule")
    assert j.status in ("ok", "warning"), job_log(j)
    on = {r.night: r.status for r in DriveNight.query.filter_by(drive_id=drive.id).all()}
    assert on == {days[1]: "ok", days[2]: "ok", TODAY: "ok"}, (on, job_log(j))
    assert "older than every good night" in job_log(j)


# ── OPS-2: syslog server that does not answer ────────────────────────────

def test_ops2_syslog_never_blocks_the_caller(monkeypatch):
    h = syslog_service.RemoteSyslogHandler("192.0.2.1", 514, "tcp", 16, "321backup", "rfc5424")

    def slow_connect():
        time.sleep(1.0)
        raise OSError(errno.ETIMEDOUT, "timed out")

    monkeypatch.setattr(h, "_connect", slow_connect)
    monkeypatch.setattr(syslog_service, "PROBLEM_AFTER", 0)
    try:
        lock = threading.Lock()
        t0 = time.monotonic()
        with lock:                                  # like drive_manager._lock held during a poll
            for i in range(50):
                h.emit(__import__("logging").makeLogRecord({"msg": f"line {i}", "levelno": 20}))
        assert time.monotonic() - t0 < 0.5, "emit() only queues"
        for _ in range(50):
            if h.failing_since is not None:
                break
            time.sleep(0.1)
        assert h.problem() and "cannot send to the syslog server" in h.problem()
    finally:
        h.close(flush_seconds=0.1)


def test_ops2_queue_is_bounded(monkeypatch):
    h = syslog_service.RemoteSyslogHandler("192.0.2.1", 514, "udp", 16, "321backup", "rfc5424")
    monkeypatch.setattr(syslog_service, "QUEUE_MAX", 5)
    h._queue = __import__("queue").Queue(maxsize=5)
    block = threading.Event()
    monkeypatch.setattr(h, "send_raw", lambda data: block.wait(5))
    try:
        for i in range(20):
            h.emit(__import__("logging").makeLogRecord({"msg": f"x{i}", "levelno": 20}))
        assert h.dropped >= 14
    finally:
        block.set()
        h.close(flush_seconds=0.5)


# ── OPS-3: a slow or dripping Kuma ───────────────────────────────────────

@pytest.fixture
def drip_server():
    stop = threading.Event()

    class Drip(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "4096")
            self.end_headers()
            for _ in range(60):
                if stop.is_set():
                    return
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.5)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Drip)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/api/push/tok"
    stop.set()
    srv.shutdown()
    srv.server_close()


def test_ops3_dripping_kuma_cannot_hang_the_caller(app, drip_server, monkeypatch):
    monkeypatch.setattr(kuma, "PUSH_DEADLINE", 1.5)
    kuma._hanging.clear()
    apply_settings(app, {"KUMA_PUSH_URL": drip_server})
    for _ in range(2):
        t0 = time.monotonic()
        ok, detail = kuma.push(app, "up", "x")
        assert not ok and "incomplete" in detail and time.monotonic() - t0 < 3, detail


@pytest.fixture
def silent_server():
    """Accepts connections and never answers (headers never come)."""
    srv = socket.create_server(("127.0.0.1", 0))
    conns = []
    stop = threading.Event()

    def accept():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conns.append(srv.accept()[0])
            except OSError:
                continue

    t = threading.Thread(target=accept, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.getsockname()[1]}/api/push/tok"
    stop.set()
    t.join(2)
    for c in conns:
        c.close()
    srv.close()


def test_ops3_silent_kuma_pushes_are_skipped_not_piled_up(app, silent_server, monkeypatch):
    monkeypatch.setattr(kuma, "PUSH_DEADLINE", 0.5)
    monkeypatch.setattr(kuma, "TIMEOUT_SECONDS", 5)
    kuma._hanging.clear()
    apply_settings(app, {"KUMA_PUSH_URL": silent_server})
    for _ in range(kuma.MAX_HANGING):
        t0 = time.monotonic()
        ok, detail = kuma.push(app, "up", "x")
        assert not ok and "no complete answer" in detail and time.monotonic() - t0 < 2, detail
    t0 = time.monotonic()
    ok, detail = kuma.push(app, "up", "x")
    assert not ok and "still waiting" in detail and time.monotonic() - t0 < 0.5, detail
    for t in list(kuma._hanging):
        t.join(10)
    kuma._hanging.clear()


# ── OPS-4: _lock not held across fsck / mount ────────────────────────────

def test_ops4_slow_fsck_does_not_block_pages_or_polls(app, initialized_drive, monkeypatch):
    d = initialized_drive("Blue-1")
    drive_manager._update_drive(d.id, dirty_since=datetime.utcnow())
    backend = get_backend(app)
    real = backend.fsck
    started = threading.Event()

    def slow_fsck(dev):
        started.set()
        time.sleep(1.5)
        return real(dev)

    monkeypatch.setattr(backend, "fsck", slow_fsck)
    errors = []

    def mount_it():
        with app.app_context():
            try:
                with drive_manager.mounted(app, d):
                    pass
            except Exception as exc:          # pragma: no cover - reported below
                errors.append(exc)

    t = threading.Thread(target=mount_it)
    t.start()
    assert started.wait(5)
    t0 = time.monotonic()
    drive_manager.current_devices()
    with drive_manager._lock:                 # a dock poll could take the lock now
        pass
    assert time.monotonic() - t0 < 0.3
    assert drive_manager.is_mounted(d), "the drive counts as busy while it is being checked"
    try:
        with pytest.raises(DriveError, match="in use by a job|being mounted or checked"):
            with drive_manager.mounted(app, d, holder="request"):
                pass
    finally:
        t.join(10)
    assert not errors and not drive_manager.is_mounted(d)


# ── OPS-7: drive pulled during the remount ───────────────────────────────

def test_ops7_pull_during_remount_is_a_drive_error(app, initialized_drive):
    d = initialized_drive("Blue-1")
    with drive_manager.mounted(app, d):
        os.rename(sim_dir(app), os.path.join(app.config["SIM_DRIVE_ROOT"], ".pulled"))
        with pytest.raises(DriveError, match="disappeared"):
            drive_manager.remount(app, d)
    assert not drive_manager.is_mounted(d)


def test_ops7_remount_after_the_poll_forgot_the_drive(app, initialized_drive):
    d = initialized_drive("Blue-1")
    with drive_manager.mounted(app, d):
        os.rename(sim_dir(app), os.path.join(app.config["SIM_DRIVE_ROOT"], ".pulled"))
        drive_manager.forget_unmounted_stale(app)
        with pytest.raises(DriveError):
            drive_manager.remount(app, d)


# ── OPS-8: ENOSPC is not a drive fault ───────────────────────────────────

def test_ops8_enospc_does_not_pause_pruning(app, nights, initialized_drive, monkeypatch):
    nights.add(TODAY)
    d = initialized_drive("Blue-1")

    def full(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(integrity, "copy_file", full)
    j = sync(app, d, trigger="schedule")
    assert j.status == "failed"
    assert "Blue-1 is full" in j.summary
    assert db.session.get(Drive, d.id).prune_hold is None
    assert Event.query.filter_by(code="SYNC_NO_SPACE").count() == 1
    assert not [n for n in os.listdir(nights_dir(app)) if n.endswith(".partial")]


# ── OPS-5: inline comments in .env ───────────────────────────────────────

def test_ops5_inline_comment_is_refused_and_reported(app, monkeypatch):
    ok, _, msg = settings_service.validate("HOLD_FLAG_PATH",
                                           "/var/lib/321backup/hold-refresh   # also in the patch")
    assert not ok and "own line" in msg
    for key, val in (("PG_BIN_DIR", "/usr/lib/postgresql/17/bin # x"), ("DRIVE_EXCLUDE", "sda # boot"),
                     ("KUMA_PUSH_URL", "http://k/api/push/x # t"), ("MOUNT_ROOT", "/mnt/321backup #")):
        assert not settings_service.validate(key, val)[0], key
    monkeypatch.setenv("HOLD_FLAG_PATH", "/var/lib/321backup/hold-refresh   # comment")
    app.config["INVALID_ENV_SETTINGS"] = []
    assert settings_service._locked_value(app, "HOLD_FLAG_PATH") == "/var/lib/321backup/hold-refresh"
    assert app.config["INVALID_ENV_SETTINGS"] == ["HOLD_FLAG_PATH"]
    assert any(a.short == "invalid settings in .env" for a in alerts.collect(app))


def test_ops5_env_example_has_no_inline_comments():
    for line in pathlib.Path(ROOT, ".env.example").read_text().splitlines():
        assert not re.match(r"^[#\s]*[A-Z_]+=.*\s#", line), line


def test_ops5_install_env_get_strips_comments(tmp_path):
    text = pathlib.Path(ROOT, "install.sh").read_text()
    fn = text[text.index("env_get() {"):text.index("\n}\n", text.index("env_get() {")) + 3]
    (tmp_path / ".env").write_text("HOLD_FLAG_PATH=/var/lib/321backup/hold-refresh   # comment\n"
                                   "SECRET_KEY='abc'\nKUMA_PUSH_URL=http://k/x\n")
    out = subprocess.run(["bash", "-c", f'APP_DIR="{tmp_path}"\n{fn}\n'
                          'env_get HOLD_FLAG_PATH; env_get SECRET_KEY; env_get KUMA_PUSH_URL; env_get NOPE'],
                         capture_output=True, text=True, check=True).stdout.splitlines()
    assert out == ["/var/lib/321backup/hold-refresh", "abc", "http://k/x"]


def test_ops5_hold_path_mismatch_with_patched_script(app, tmp_path, monkeypatch):
    from app.services import restore
    script = tmp_path / "refresh-test-db.sh"
    script.write_text("HOLD=/var/lib/321backup/hold-refresh\nif [ -e \"$HOLD\" ]; then exit 0; fi\n")
    monkeypatch.setattr(restore, "REFRESH_SCRIPT", str(script))
    found = [a for a in alerts.collect(app) if a.short == "hold flag path not in the refresh script"]
    assert found and found[0].down                     # tests use a tmp HOLD_FLAG_PATH
    apply_settings(app, {"HOLD_FLAG_PATH": "/var/lib/321backup/hold-refresh"})
    assert not [a for a in alerts.collect(app) if a.short == "hold flag path not in the refresh script"]


# ── OPS-6 / OPS-11 / OPS-13: install.sh ──────────────────────────────────

def test_ops6_ops11_ops13_install_sh_checks():
    text = pathlib.Path(ROOT, "install.sh").read_text()
    # OPS-11: refuses while a job runs, and stops the old service before taking over its files.
    assert "WHERE status IN ('running', 'queued')" in text and "--force" in text
    i_stop = text.index("systemctl stop \"$SERVICE\" && info \"stopped the running")
    i_chown = text.index('chown -R "$RUN_USER:$RUN_GROUP" "$STATE_DIR"')
    assert i_stop < i_chown
    # OPS-6: root-run files must not be writable by others and must match git; changes are shown.
    assert "8#022" in text and "status --porcelain -- install.sh deploy/" in text
    assert 'confirm_change "$HELPER_DST"' in text and 'confirm_change "$SUDOERS_DST"' in text
    # OPS-13: logrotate rule check.
    assert "/etc/logrotate.d/*" in text and "setfacl -m u:$RUN_USER:r $log" in text
    assert subprocess.run(["bash", "-n", os.path.join(ROOT, "install.sh")]).returncode == 0


def test_ops13_unreadable_log_names_the_cause(app, monkeypatch, tmp_path):
    log = tmp_path / "pg-refresh.log"
    log.write_text("")
    apply_settings(app, {"REFRESH_LOG": str(log)})
    monkeypatch.setattr(watchdog.os, "access", lambda p, m: False)
    lvl, msg = watchdog.refresh_problem(app, now=datetime.combine(TODAY, datetime.min.time()) + timedelta(hours=9))
    assert "logrotate" in msg and "install.sh" in msg


# ── OPS-9 / OPS-10: wording and defaults ─────────────────────────────────

def test_ops9_readme_does_not_offer_repair_for_unrecognized():
    readme = pathlib.Path(ROOT, "README.md").read_text()
    row = [line for line in readme.splitlines() if "Unrecognized 321Backup drive" in line]
    assert row and all("Check & repair filesystem" not in r for r in row)


def test_ops10_no_stale_paths_or_role_names():
    assert settings_service.ENV_FILE_HINT.endswith("/.env") and "/opt/" not in settings_service.ENV_FILE_HINT
    assert settings_service.SCHEMA_MAP["LOCAL_PG_USER"]["default"] == ""
    for rel in ("app/services/alerts.py", "app/templates/settings.html", "app/static/js/restore.js",
                "app/routes/settings_api.py", "app/services/settings_service.py"):
        text = pathlib.Path(ROOT, rel).read_text()
        assert "/opt/321Backup" not in text and "backup321" not in text, rel
