"""Drive encryption (simulated LUKS2 backend): key store, recovery passphrase, encrypting
new and existing drives, the key check on insert, personal keys, a new headset key, a new
master key and crypto-erase. The real helper is exercised by test_helper_luks.py."""
import json
import os

import pytest

from app import db
from app.models import Drive, Event, Job
from app.services import drive_keys, drive_manager, jobs
from app.services.drives import get_backend
from app.services.drives.base import DriveError
from conftest import TODAY, apply_settings, job_log, run_job


def sim_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key)


def luks(app, key="blue-1"):
    with open(os.path.join(sim_dir(app, key), "luks.json")) as fh:
        return json.load(fh)


def setup_keys(app, client):
    r = client.post("/api/keys/init", json={})
    assert r.status_code == 200, r.get_json()
    r = client.post("/api/keys/recovery/new", json={}).get_json()
    pw = r["passphrase"]
    assert drive_keys.valid_passphrase(pw)
    r2 = client.post("/api/keys/recovery/confirm", json={"token": r["token"], "last_group": pw[-4:]})
    assert r2.status_code == 200, r2.get_json()
    drive_keys.forget_cache()
    return pw


def dev_of(app, drive):
    return drive_manager.device_of(app, drive)


def run_queued(app):
    """Run every queued job (oldest first) synchronously."""
    out = []
    while True:
        db.session.expire_all()
        job = Job.query.filter_by(status="queued").order_by(Job.id).first()
        if job is None:
            return out
        jobs.run_job_now(app, job.id)
        db.session.expire_all()
        out.append(db.session.get(Job, job.id))


def pull(app, key="blue-1"):
    os.rename(sim_dir(app, key), sim_dir(app, "." + key + "-pulled"))
    drive_manager.poll(app)


def reinsert(app, key="blue-1"):
    os.rename(sim_dir(app, "." + key + "-pulled"), sim_dir(app, key))
    drive_manager.poll(app)


def test_passphrase_format_and_ids():
    p = drive_keys.new_passphrase()
    assert drive_keys.valid_passphrase(p) and len(p) == 29
    assert drive_keys.normalize(p.lower().replace("-", " ")) == p
    assert drive_keys.recovery_id(p) == drive_keys.recovery_id(p) != drive_keys.recovery_id(drive_keys.new_passphrase())
    assert not drive_keys.valid_passphrase("ABCD-EFGH")


def test_without_recovery_new_drives_are_not_encrypted(app, client, sim_drive, initialized_drive):
    d = initialized_drive("Blue-1")
    assert not d.encrypted
    assert "set a recovery passphrase" in job_log(Job.query.filter_by(kind="initialize").one())
    client.post("/api/keys/init", json={})
    drive_keys.forget_cache()
    sim_drive("red-1")
    job = run_job(app, "initialize", "drive_manager.run_initialize",
                  params={"device_key": "red-1", "name": "Red-1", "notes": "", "force": False})
    assert job.status == "warning" and "WARNING not encrypted" in job_log(job)


def test_recovery_confirm_needs_the_last_group(app, client):
    client.post("/api/keys/init", json={})
    r = client.post("/api/keys/recovery/new", json={}).get_json()
    bad = client.post("/api/keys/recovery/confirm", json={"token": r["token"], "last_group": "ZZZZ"})
    assert bad.status_code == 400
    assert get_backend(app).keystore_status()["recovery"] is None
    ok = client.post("/api/keys/recovery/confirm", json={"token": r["token"], "last_group": r["passphrase"][-4:]})
    assert ok.status_code == 200
    again = client.post("/api/keys/recovery/confirm", json={"token": r["token"], "last_group": r["passphrase"][-4:]})
    assert again.status_code == 400, "a staged passphrase is used once"
    ev = Event.query.filter_by(code="KEYS_RECOVERY_CHANGED").one()
    assert r["passphrase"] not in ev.message and r["passphrase"][-4:] not in (ev.message or "")


def test_new_drive_is_encrypted_with_both_keys(app, client, initialized_drive):
    pw = setup_keys(app, client)
    d = initialized_drive("Blue-1")
    assert d.encrypted and d.master_key_at is not None
    s = drive_keys.summarize(d, drive_keys.keystore(app))
    assert s["state"] == "ok", s
    roles = sorted(x["role"] for x in s["slots"])
    assert roles == ["headset", "recovery"]
    backend = get_backend(app)
    dev = dev_of(app, d)
    assert dev.encrypted
    assert backend.luks_test(dev, "stdin", passphrase=pw) is not None
    # It is used like any other drive.
    drive_manager.poll(app)
    with drive_manager.mounted(app, d) as path:
        assert os.path.isfile(os.path.join(path, ".321backup", "drive.json"))


def test_encrypt_existing_drive_in_place_keeps_its_backups(app, client, nights, initialized_drive):
    nights.days(2, end=TODAY)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    job = run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id})
    assert job.status in ("ok", "warning"), job_log(job)
    setup_keys(app, client)
    r = client.post(f"/api/drives/{d.id}/encrypt", json={})
    assert r.status_code == 202, r.get_json()
    done = run_queued(app)
    enc = [j for j in done if j.kind == "encrypt"]
    assert [j.status for j in enc] == ["ok"], [job_log(j) for j in done]
    d = db.session.get(Drive, d.id)
    assert d.encrypted and d.crypt_pending is None and d.key_state
    assert Event.query.filter_by(code="DRIVE_ENCRYPTED").count() == 1
    job = run_job(app, "scrub", "scrub.run_scrub", drive_id=d.id,
                  params={"drive_id": d.id, "nights": None, "due_only": False})
    assert job.status == "ok", job_log(job)
    assert d.to_dict()["night_count"] == 2


def test_interrupted_encryption_resumes_on_insert_and_blocks_use(app, client, initialized_drive):
    setup_keys(app, client)
    apply_settings(app, {"ENCRYPT_NEW_DRIVES": "false"})
    app.config["ENCRYPT_NEW_DRIVES"] = False
    d = initialized_drive("Blue-1")
    assert not d.encrypted
    drive_manager.poll(app)
    open(os.path.join(sim_dir(app), "crypt_interrupt"), "w").close()
    client.post(f"/api/drives/{d.id}/encrypt", json={})
    (job,) = run_queued(app)
    assert job.status == "failed"
    d = db.session.get(Drive, d.id)
    assert d.crypt_pending == "encrypt" and d.crypt_error
    with pytest.raises(DriveError, match="not finished|has not finished"):
        with drive_manager.mounted(app, d):
            pass
    pull(app)
    reinsert(app)
    done = run_queued(app)
    kinds = [(j.kind, j.status) for j in done]
    assert kinds[0] == ("encrypt", "ok"), [job_log(j) for j in done]
    d = db.session.get(Drive, d.id)
    assert d.crypt_pending is None and d.crypt_error is None and d.encrypted


def test_personal_key_add_and_remove(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    r = client.post(f"/api/drives/{d.id}/keys/add", json={"label": "Dan's key"}).get_json()
    pw = r["passphrase"]
    c = client.post(f"/api/drives/{d.id}/keys/add/confirm", json={"token": r["token"], "last_group": pw[-4:]})
    assert c.status_code == 200, c.get_json()
    slot = c.get_json()["slot"]
    d = db.session.get(Drive, d.id)
    s = drive_keys.summarize(d, drive_keys.keystore(app))
    extra = [x for x in s["slots"] if x["role"] == "extra"]
    assert extra and extra[0]["label"] == "Dans key" and extra[0]["slot"] == slot
    assert get_backend(app).luks_test(dev_of(app, d), "stdin", passphrase=pw) == slot
    t = client.post("/api/keys/test", json={"passphrase": pw.lower(), "drive_id": d.id}).get_json()
    assert t["slot"] == slot and t["role"] == "extra"
    rm = client.post(f"/api/drives/{d.id}/keys/remove", json={"slot": slot})
    assert rm.status_code == 200, rm.get_json()
    assert get_backend(app).luks_test(dev_of(app, d), "stdin", passphrase=pw) is None
    assert Event.query.filter_by(code="DRIVE_KEY_ADDED").count() == 1
    assert Event.query.filter_by(code="DRIVE_KEY_REMOVED").count() == 1


def test_removing_the_last_managed_keys_is_refused(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    s = drive_keys.summarize(db.session.get(Drive, d.id), drive_keys.keystore(app))
    hs = next(x["slot"] for x in s["slots"] if x["role"] == "headset")
    rs = next(x["slot"] for x in s["slots"] if x["role"] == "recovery")
    assert client.post(f"/api/drives/{d.id}/keys/remove", json={"slot": hs}).status_code == 400
    assert client.post(f"/api/drives/{d.id}/keys/remove", json={"slot": rs}).status_code == 400


def test_new_headset_key_reaches_drives_in_and_out_of_the_dock(app, client, initialized_drive):
    setup_keys(app, client)
    a = initialized_drive("Blue-1")
    b = initialized_drive("Red-1")
    drive_manager.poll(app)
    pull(app, "red-1")
    old = drive_keys.keystore(app, fresh=True)["headset"]["id"]
    r = client.post("/api/keys/headset/rotate", json={})
    assert r.status_code == 200, r.get_json()
    done = run_queued(app)
    assert [j.kind for j in done] == ["keys"] and done[0].status == "ok", [job_log(j) for j in done]
    st = drive_keys.keystore(app, fresh=True)
    assert st["headset"]["id"] != old and st["prev"]["id"] == old
    a = db.session.get(Drive, a.id)
    assert drive_keys.summarize(a, st)["state"] == "ok"
    assert [x["tag"] for x in drive_keys.summarize(a, st)["slots"] if x["role"] == "headset"] == [st["headset"]["id"]]
    assert drive_keys.summarize(db.session.get(Drive, b.id), st)["state"] == "update"
    # Red-1 still needs the previous key: forgetting it is refused without confirmation.
    assert client.post("/api/keys/headset/forget-prev", json={}).status_code == 409
    reinsert(app, "red-1")
    done = run_queued(app)
    assert ("keys", "ok") in [(j.kind, j.status) for j in done], [job_log(j) for j in done]
    assert drive_keys.summarize(db.session.get(Drive, b.id), st)["state"] == "ok"
    assert client.post("/api/keys/headset/forget-prev", json={}).status_code == 200
    assert drive_keys.keystore(app, fresh=True)["prev"] is None


def test_new_recovery_passphrase_replaces_the_old_one(app, client, initialized_drive):
    old = setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    new = setup_keys(app, client)
    done = run_queued(app)
    assert done and all(j.status == "ok" for j in done), [job_log(j) for j in done]
    dev = dev_of(app, d)
    b = get_backend(app)
    assert b.luks_test(dev, "stdin", passphrase=new) is not None
    assert b.luks_test(dev, "stdin", passphrase=old) is None
    assert drive_keys.summarize(db.session.get(Drive, d.id), drive_keys.keystore(app))["state"] == "ok"


def test_adopt_existing_recovery_passphrase(app, client, initialized_drive):
    pw = setup_keys(app, client)
    d = initialized_drive("Blue-1")
    st = drive_keys.keystore(app, fresh=True)
    assert client.post("/api/keys/recovery/adopt", json={"passphrase": "nope"}).status_code == 400
    r = client.post("/api/keys/recovery/adopt", json={"passphrase": pw.lower().replace("-", " ")})
    assert r.status_code == 200, r.get_json()
    assert drive_keys.keystore(app, fresh=True)["recovery"]["id"] == st["recovery"]["id"]


def test_new_master_key_drops_personal_keys(app, client, initialized_drive):
    pw = setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    r = client.post(f"/api/drives/{d.id}/keys/add", json={"label": "spare"}).get_json()
    client.post(f"/api/drives/{d.id}/keys/add/confirm", json={"token": r["token"], "last_group": r["passphrase"][-4:]})
    master = luks(app)["master"]
    assert client.post(f"/api/drives/{d.id}/rekey", json={"confirm": "wrong"}).status_code == 400
    assert client.post(f"/api/drives/{d.id}/rekey", json={"confirm": "Blue-1"}).status_code == 202
    done = run_queued(app)
    assert [(j.kind, j.status) for j in done] == [("rekey", "warning")], [job_log(j) for j in done]
    assert luks(app)["master"] != master
    d = db.session.get(Drive, d.id)
    s = drive_keys.summarize(d, drive_keys.keystore(app))
    assert s["state"] == "ok" and sorted(x["role"] for x in s["slots"]) == ["headset", "recovery"]
    b = get_backend(app)
    assert b.luks_test(dev_of(app, d), "stdin", passphrase=pw) is not None
    assert b.luks_test(dev_of(app, d), "stdin", passphrase=r["passphrase"]) is None
    assert "personal" in job_log(done[0])


def test_crypto_erase(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    assert client.post(f"/api/drives/{d.id}/erase", json={"confirm": "blue-1"}).status_code == 400
    assert client.post(f"/api/drives/{d.id}/erase", json={"confirm": "Blue-1"}).status_code == 202
    done = run_queued(app)
    assert [(j.kind, j.status) for j in done] == [("erase", "warning")], [job_log(j) for j in done]
    d = db.session.get(Drive, d.id)
    assert d.fs_uuid is None and not d.encrypted
    assert not os.path.exists(os.path.join(sim_dir(app), "luks.json"))
    drive_manager.poll(app)
    assert drive_manager.device_kind("blue-1") == "blank"


def test_drive_without_any_stored_key_is_reported(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    data = luks(app)
    data["slots"] = {"5": "0" * 64}
    data["tokens"] = {}
    with open(os.path.join(sim_dir(app), "luks.json"), "w") as fh:
        json.dump(data, fh)
    job = run_job(app, "keys", "drive_keys.run_key_sync", drive_id=d.id, params={"drive_id": d.id})
    assert job.status == "failed" and "none of the keys" in job.summary
    d = db.session.get(Drive, d.id)
    assert drive_keys.summarize(d)["state"] == "problem"
    assert Event.query.filter_by(code="DRIVE_KEYS_PROBLEM").count() == 1
    with pytest.raises(DriveError):
        with drive_manager.mounted(app, d):
            pass


def test_keys_page_and_overview(app, client, initialized_drive):
    page = client.get("/keys").get_data(as_text=True)
    assert "Keys" in page and "no login" in page.lower()
    setup_keys(app, client)
    initialized_drive("Blue-1")
    o = client.get("/api/keys").get_json()
    assert o["ready"] and o["drives"][0]["state"] == "ok"
    assert "passphrase" not in json.dumps(o["keystore"]).lower()
    page = client.get(f"/drives/{o['drives'][0]['id']}").get_data(as_text=True)
    assert "Encryption" in page


# ── Linux backend parsing (no hardware) ──────────────────────────────────

def test_linux_sees_an_unlocked_luks_drive_and_parses_dumps():
    from app.services.drives.linux import LinuxBackend, parse_luks_dump
    be = LinuxBackend(mount_root="/mnt/321backup", transports=("usb",), exclude=(), helper="/bin/false",
                      owner="backup321")
    u = "c0ffee00-0000-4000-8000-000000000001"
    crypt = {"name": f"321b-{u}", "path": f"/dev/mapper/321b-{u}", "type": "crypt", "fstype": "ext4",
             "label": "321B-Blue-1", "uuid": u, "mountpoints": ["/mnt/321backup/" + u]}
    part = {"name": "sdb1", "path": "/dev/sdb1", "type": "part", "fstype": "crypto_LUKS", "label": "321B-Blue-1",
            "uuid": u, "mountpoints": [None], "children": [crypt]}
    disk = {"name": "sdb", "path": "/dev/sdb", "serial": "S5", "vendor": "Samsung", "model": "T7", "size": 10 ** 12,
            "tran": "usb", "type": "disk", "fstype": None, "label": None, "uuid": None, "mountpoints": [None],
            "hotplug": True, "children": [part]}
    (dev,) = be.devices_from_lsblk([disk])
    assert dev.encrypted and dev.is_321 and dev.fs_uuid == u and dev.fs_device == "/dev/sdb1"
    assert dev.crypt_path == f"/dev/mapper/321b-{u}" and dev.mountpoint == "/mnt/321backup/" + u
    assert dev.to_dict()["encrypted"] is True
    # Mounted somewhere else (not under MOUNT_ROOT): ignored like any foreign mount.
    crypt["mountpoints"] = ["/home"]
    assert be.devices_from_lsblk([disk]) == []

    meta = {"keyslots": {"0": {"type": "luks2"}, "1": {"type": "luks2"}, "2": {"type": "reencrypt"}},
            "tokens": {"0": {"type": "321backup", "keyslots": ["0"], "role": "headset", "tag": "abc", "label": "",
                             "created": "2026-01-01T00:00:00Z"},
                       "1": {"type": "luks2-keyring", "keyslots": ["1"]}}}
    out = parse_luks_dump(f"uuid={u}\nlabel=321B-Blue-1\n---json---\n" + json.dumps(meta))
    assert out["keyslots"] == [0, 1] and out["reencrypt"] is True and out["uuid"] == u
    assert list(out["tokens"].values())[0]["role"] == "headset" and len(out["tokens"]) == 1
    with pytest.raises(DriveError):
        parse_luks_dump("garbage")


def test_linux_passphrases_go_on_stdin_never_argv(monkeypatch):
    from app.services.drives.linux import LinuxBackend
    be = LinuxBackend(mount_root="/mnt/321backup", transports=("usb",), exclude=(), helper="/usr/local/sbin/h",
                      owner="backup321")
    calls = []

    def fake(argv, timeout, input=None):
        calls.append((argv, input))

        class R:
            returncode = 0
            stdout = "3\n"
            stderr = ""
        return R()
    monkeypatch.setattr(be, "_run", fake)
    from app.services.drives.base import DeviceInfo
    dev = DeviceInfo(key="S5", dev_path="/dev/sdb", part_path="/dev/sdb1", serial="S5", model="T7", size_bytes=1,
                     fs_type="crypto_LUKS", fs_label="321B-Blue-1", fs_uuid=None, mountpoint=None, bay=None)
    pw = "ABCD-EFGH-JKLM-NPQR-STUV-WXYZ"
    assert be.luks_add(dev, "headset", "stdin", "extra", "k1", "Dan", passphrase=pw) == 3
    assert be.luks_test(dev, "stdin", passphrase=pw) == 3
    be.recovery_set(pw, "r123")
    for argv, inp in calls:
        assert pw not in " ".join(argv) and inp == pw
    with pytest.raises(DriveError):
        be.luks_add(dev, "headset", "stdin", "extra", "bad tag!", passphrase=pw)


# ── review fixes ─────────────────────────────────────────────────────────

def test_keys_not_replaced_while_an_encryption_is_unfinished(app, client, initialized_drive):
    setup_keys(app, client)
    apply_settings(app, {"ENCRYPT_NEW_DRIVES": "false"})
    app.config["ENCRYPT_NEW_DRIVES"] = False
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    open(os.path.join(sim_dir(app), "crypt_interrupt"), "w").close()
    client.post(f"/api/drives/{d.id}/encrypt", json={})
    run_queued(app)
    assert db.session.get(Drive, d.id).crypt_pending == "encrypt"
    r = client.post("/api/keys/headset/rotate", json={})
    assert r.status_code == 409 and "Blue-1" in r.get_json()["error"]
    # Finished: rotation works, and the drive gets the new key on its next check.
    client.post(f"/api/drives/{d.id}/encrypt", json={})
    run_queued(app)
    assert db.session.get(Drive, d.id).crypt_pending is None
    assert client.post("/api/keys/headset/rotate", json={}).status_code == 200
    run_queued(app)
    st = drive_keys.keystore(app, fresh=True)
    assert drive_keys.summarize(db.session.get(Drive, d.id), st)["state"] == "ok"


def test_unfinished_rekey_resumes_after_headset_key_was_replaced(app, client, initialized_drive):
    """Rotation is refused while a re-key is unfinished; if one is left unfinished on a
    drive that is away anyway, resuming uses the previous key and adds the current one."""
    pw = setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    open(os.path.join(sim_dir(app), "crypt_interrupt"), "w").close()
    client.post(f"/api/drives/{d.id}/rekey", json={"confirm": "Blue-1"})
    (job,) = run_queued(app)
    assert job.status == "failed" and db.session.get(Drive, d.id).crypt_pending == "rekey"
    # Simulate an older install that replaced the key anyway (no app check).
    get_backend(app).keystore_rotate()
    drive_keys.forget_cache()
    pull(app)
    reinsert(app)
    done = run_queued(app)
    assert ("rekey", "warning") in [(j.kind, j.status) for j in done] or \
        ("rekey", "ok") in [(j.kind, j.status) for j in done], [job_log(j) for j in done]
    d = db.session.get(Drive, d.id)
    st = drive_keys.keystore(app, fresh=True)
    assert d.crypt_pending is None and drive_keys.summarize(d, st)["state"] == "ok"
    assert get_backend(app).luks_test(dev_of(app, d), "headset") is not None
    assert get_backend(app).luks_test(dev_of(app, d), "stdin", passphrase=pw) is not None


def test_failure_before_a_rekey_starts_does_not_block_the_drive(app, client, initialized_drive, monkeypatch):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    backend = get_backend(app)

    def busy(*a, **k):
        raise DriveError("another 321backup-helper is running")
    monkeypatch.setattr(backend, "reencrypt", busy)
    client.post(f"/api/drives/{d.id}/rekey", json={"confirm": "Blue-1"})
    (job,) = run_queued(app)
    assert job.status == "failed"
    d = db.session.get(Drive, d.id)
    assert d.crypt_pending is None and "another 321backup-helper" in d.crypt_error
    with drive_manager.mounted(app, d):
        pass


def test_add_confirm_keeps_the_passphrase_when_the_drive_is_not_docked(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    r = client.post(f"/api/drives/{d.id}/keys/add", json={"label": "spare"}).get_json()
    pull(app)
    assert client.post(f"/api/drives/{d.id}/keys/add/confirm",
                       json={"token": r["token"], "last_group": r["passphrase"][-4:]}).status_code == 409
    reinsert(app)
    run_queued(app)
    c = client.post(f"/api/drives/{d.id}/keys/add/confirm", json={"token": r["token"], "last_group": r["passphrase"][-4:]})
    assert c.status_code == 200, c.get_json()


def test_normalize_keeps_foreign_passphrases():
    assert drive_keys.normalize("  my Own Secret ") == "my Own Secret"
    p = drive_keys.new_passphrase()
    assert drive_keys.normalize(p.lower()) == p


def test_without_recovery_a_recovery_slot_is_not_called_stale(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    st = drive_keys.keystore(app, fresh=True)
    st["recovery"] = None
    assert drive_keys.summarize(db.session.get(Drive, d.id), st)["state"] == "ok"
