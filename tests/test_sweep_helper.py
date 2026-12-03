"""Helper-group fixes: cancellable encrypt / re-key (sim and linux backends), app timeouts
longer than the helper's lock wait, stale LUKS mappings of a pulled drive, and the helper's
script-level guards (KDF of passphrase slots, init checks before wiping)."""
import os
import re
import time

import pytest

from app import db
from app.models import Drive
from app.services import drive_manager
from app.services.drives import get_backend, linux
from app.services.drives.base import DeviceInfo, DriveError
from app.services.drives.linux import LinuxBackend
from conftest import apply_settings
from test_encryption import setup_keys

HERE = os.path.dirname(os.path.abspath(__file__))
HELPER = os.path.join(HERE, "..", "deploy", "321backup-helper")


def _plain_drive(app, client, initialized_drive):
    setup_keys(app, client)
    apply_settings(app, {"ENCRYPT_NEW_DRIVES": "false"})
    app.config["ENCRYPT_NEW_DRIVES"] = False
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    return d


def test_sim_encrypt_cancel_leaves_it_pending_and_resumable(app, client, initialized_drive):
    d = _plain_drive(app, client, initialized_drive)
    be = get_backend(app)
    dev = drive_manager.device_of(app, d)
    with pytest.raises(DriveError, match="cancelled"):
        be.encrypt(dev, cancel=lambda: True)
    dev = drive_manager.device_of(app, db.session.get(Drive, d.id))
    assert be.luks_dump(dev)["reencrypt"] is True
    assert be.encrypt(dev, cancel=lambda: False) == "encrypted"
    assert be.luks_dump(dev)["reencrypt"] is False


def test_sim_rekey_cancel_leaves_it_pending_and_resumable(app, client, initialized_drive):
    d = _plain_drive(app, client, initialized_drive)
    be = get_backend(app)
    dev = drive_manager.device_of(app, d)
    be.encrypt(dev)
    slot = be.luks_test(dev, "headset")
    with pytest.raises(DriveError, match="cancelled"):
        be.reencrypt(dev, slot, cancel=lambda: True)
    assert be.luks_dump(dev)["reencrypt"] is True
    assert be.reencrypt(dev, be.luks_test(dev, "headset")) == "re-keyed"
    assert be.luks_test(dev, "recovery") is not None


def test_linux_cancel_sends_term_and_waits_for_a_clean_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(linux, "CANCEL_POLL_SECONDS", 0.05)
    mark = tmp_path / "stopped"
    calls = []

    def cancel():
        calls.append(1)
        return len(calls) >= 3

    lb = LinuxBackend()
    t0 = time.monotonic()
    script = f"trap 'sleep 0.3; echo stopped > {mark}; exit 1' TERM; while :; do sleep 0.05; done"
    with pytest.raises(DriveError, match="cancelled; it resumes"):
        lb._run(["bash", "-c", script], timeout=60, cancel=cancel)
    assert time.monotonic() - t0 < 10
    # Waited for the command to end, not just signalled it.
    assert mark.read_text().strip() == "stopped"


def test_linux_cancel_after_success_is_not_an_error(monkeypatch):
    monkeypatch.setattr(linux, "CANCEL_POLL_SECONDS", 0.05)
    lb = LinuxBackend()
    res = lb._run(["bash", "-c", "trap '' TERM; sleep 0.3; echo done"], timeout=60, cancel=lambda: True)
    assert res.returncode == 0 and res.stdout.strip() == "done"


def test_linux_cancellable_command_runs_in_its_own_session(monkeypatch):
    """sudo ignores a signal sent from its parent's process group: the TERM of a cancel
    reaches the helper only when sudo runs in a session of its own."""
    monkeypatch.setattr(linux, "CANCEL_POLL_SECONDS", 0.05)
    lb = LinuxBackend()
    res = lb._run(["bash", "-c", "ps -o sid= -p $$"], timeout=60, cancel=lambda: False)
    assert int(res.stdout.strip()) != os.getsid(0)


def test_linux_encrypt_and_reencrypt_pass_cancel_on(monkeypatch):
    lb = LinuxBackend()
    seen = []
    monkeypatch.setattr(lb, "_helper", lambda *a, **k: seen.append((a, k)) or "ok")
    monkeypatch.setattr(lb, "_live_mountpoints", lambda dev, stale=False: [])
    dev = DeviceInfo(key="S5", dev_path="/dev/sdb", part_path="/dev/sdb1", serial="S5", model="T7",
                     size_bytes=10 ** 12, fs_type="crypto_LUKS", fs_label="321B-Blue-1",
                     fs_uuid="c0ffee00-0000-4000-8000-000000000001", mountpoint=None, bay=None)
    flag = lambda: False  # noqa: E731
    lb.encrypt(dev, cancel=flag)
    lb.reencrypt(dev, 2, cancel=flag)
    assert [a[0] for a, _ in seen] == ["encrypt", "reencrypt"]
    assert all(k["cancel"] is flag and k["timeout"] == linux.CRYPT_LONG_TIMEOUT for _, k in seen)


def _helper_lock_waits():
    text = open(HELPER).read()
    m = re.search(r'case "\$verb" in\n\s+([^)]+)\) lock_wait=(\d+) ;;\n\s+\*\) lock_wait=(\d+) ;;', text)
    assert m, "lock_wait table not found in the helper"
    quick = [v.strip() for v in m.group(1).split("|")]
    return quick, int(m.group(2)), int(m.group(3))


def test_app_timeouts_exceed_the_helper_lock_wait(monkeypatch):
    """A helper waiting for its lock must answer 'busy' (exit 75) before the app's own
    timeout kills it and reports a failure."""
    quick, quick_wait, long_wait = _helper_lock_waits()
    assert "probe" in quick and "mount" in quick and "keystore-*" in quick
    assert "fsck" not in quick and "umount" not in quick
    lb = LinuxBackend()
    timeouts = {}

    def fake(*args, timeout=120, **kw):
        timeouts[args[0]] = timeout
        return {"luks-dump": "uuid=x\nlabel=y\n---json---\n{}", "keystore-status": "{}",
                "luks-test": "1", "luks-add": "1", "fsck": "e2fsck-exit=0", "probe": ""}.get(args[0], "")

    monkeypatch.setattr(lb, "_helper", fake)
    monkeypatch.setattr(lb, "_live_mountpoints", lambda dev, stale=False: [])
    monkeypatch.setattr(os.path, "ismount", lambda p: True)
    u = "c0ffee00-0000-4000-8000-000000000001"
    dev = DeviceInfo(key="S5", dev_path="/dev/sdb", part_path="/dev/sdb1", serial="S5", model="T7",
                     size_bytes=10 ** 12, fs_type="crypto_LUKS", fs_label="321B-Blue-1", fs_uuid=u,
                     mountpoint=None, bay=None)
    lb.probe_marker(dev)
    lb.mount(dev)
    lb.keystore_status()
    lb.keystore_init()
    lb.keystore_rotate()
    lb.keystore_forget_prev()
    lb.recovery_set("ABCD-EFGH-JKMN-PQRS-TUVW-XY23", "r1")
    lb.luks_dump(dev)
    lb.luks_retag(dev, 1, "extra", "k1")
    lb.header_backup(dev)
    lb.luks_test(dev, "recovery")
    lb.luks_add(dev, "headset", "recovery", "recovery", "r1")
    lb.luks_kill(dev, 1)
    lb.crypto_erase(dev, u)
    lb.fsck(dev)
    lb.unmount_path("/mnt/321backup/" + u)
    for verb, t in timeouts.items():
        is_quick = verb in quick or (verb.startswith("keystore-") and "keystore-*" in quick)
        wait = quick_wait if is_quick else long_wait
        assert t >= wait + 10, f"{verb}: app timeout {t}s vs helper lock wait {wait}s"


def test_stale_mapping_of_a_pulled_drive_is_not_this_drives_mount(monkeypatch):
    u = "c0ffee00-0000-4000-8000-000000000001"
    mapper = f"/dev/mapper/321b-{u}"
    lb = LinuxBackend()
    dev = DeviceInfo(key="S5", dev_path="/dev/sdc", part_path="/dev/sdc1", serial="S5", model="T7",
                     size_bytes=10 ** 12, fs_type="crypto_LUKS", fs_label="321B-Blue-1", fs_uuid=u,
                     mountpoint=None, bay=None)
    real_exists = os.path.exists
    monkeypatch.setattr(os.path, "exists", lambda p: True if p == mapper else real_exists(p))
    monkeypatch.setattr(LinuxBackend, "_mapper_backed_by", staticmethod(lambda m, fs: False))
    assert os.path.realpath(mapper) not in lb._sources(dev)
    # Unmounting still finds (and detaches) it.
    assert os.path.realpath(mapper) in lb._sources(dev, stale=True)
    monkeypatch.setattr(LinuxBackend, "_mapper_backed_by", staticmethod(lambda m, fs: True))
    assert os.path.realpath(mapper) in lb._sources(dev)


def test_helper_script_guards():
    text = open(HELPER).read()
    # Passphrase slots get a bounded argon2id; only headset's key uses the fast KDF.
    assert "readonly HUMAN_KDF=(--pbkdf argon2id --pbkdf-memory 262144 --pbkdf-parallel 2)" in text
    assert re.search(r'luksAddKey -q -v "\$\{HUMAN_KDF\[@\]\}"', text)
    # init: encryption preconditions are checked before anything is wiped.
    init = text[text.index("do_init() {"):text.index("# ── key store and key slots")]
    assert init.index('key_ok "$RECOVERY_KEY"') < init.index("wipefs -a")
    assert init.index("check_mount_root") < init.index("wipefs -a")
    # The mapping opened by init is closed by a trap set right after it was opened.
    assert re.search(r'luks_open "\$part" "\$mname"\n(\s*#.*\n)*\s*trap .luks_close', init)
    # probe and fsck clear a dead mapping before their "is mounted" check.
    for verb in ("do_probe", "do_fsck"):
        body = text[text.index(f"{verb}() {{"):]
        body = body[:body.index("\n}\n")]
        assert body.index("clear_stale_mapping") < body.index("is mounted")
    # The shrink of an in-place encryption runs outside the service's cgroup.
    assert 'outside_service resize2fs' in text and 'outside_service e2fsck -f -p' in text
