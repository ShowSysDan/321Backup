"""Sweep fixes around drive keys, the explorer CSV export, the drive page fallback and the
Host guard (sim backend)."""
import io
import os
from datetime import date, timedelta

import pytest

from app import db
from app.models import Drive, DriveNight, Job, SourceNight
from app.services import drive_keys, drive_manager, jobs, take
from app.services.drives import get_backend
from app.services.drives.base import DriveError
from conftest import apply_settings, job_log, run_job


def setup_keys(app, client):
    assert client.post("/api/keys/init", json={}).status_code == 200
    r = client.post("/api/keys/recovery/new", json={}).get_json()
    pw = r["passphrase"]
    assert client.post("/api/keys/recovery/confirm",
                       json={"token": r["token"], "last_group": pw[-4:]}).status_code == 200
    drive_keys.forget_cache()
    return pw


def sim_dir(app, key):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key)


def pull(app, key="blue-1"):
    os.rename(sim_dir(app, key), sim_dir(app, "." + key + "-pulled"))
    drive_manager.poll(app)


def run_queued(app):
    out = []
    while True:
        db.session.expire_all()
        job = Job.query.filter_by(status="queued").order_by(Job.id).first()
        if job is None:
            return out
        jobs.run_job_now(app, job.id)
        db.session.expire_all()
        out.append(db.session.get(Job, job.id))


def _busy_keystore(monkeypatch, app):
    def boom():
        raise DriveError("timed out waiting for the helper lock")
    monkeypatch.setattr(get_backend(app), "keystore_status", boom)
    drive_keys.forget_cache()


# ── #17 / #30: a key store that cannot be read is not "no keys" ──────────

def test_unreadable_keystore_is_flagged_and_not_cached(app, client, monkeypatch):
    setup_keys(app, client)
    backend = get_backend(app)
    real = backend.keystore_status
    _busy_keystore(monkeypatch, app)
    st = drive_keys.keystore(app)
    assert st["unavailable"] and st["headset"] is None
    with pytest.raises(DriveError, match="could not be read"):
        drive_keys.ready(app)
    # The failure is kept a few seconds for page loads only; a decision (fresh) asks again.
    monkeypatch.setattr(backend, "keystore_status", real)
    assert drive_keys.keystore(app)["unavailable"]
    assert drive_keys.ready(app, fresh=True) is True
    assert drive_keys.ready(app) is True
    assert client.get("/keys").status_code == 200


def test_initialize_refuses_to_fall_back_to_plaintext_when_the_keystore_is_unreadable(
        app, client, sim_drive, monkeypatch):
    setup_keys(app, client)
    sim_drive("blue-1")
    _busy_keystore(monkeypatch, app)
    job = run_job(app, "initialize", "drive_manager.run_initialize",
                  params={"device_key": "blue-1", "name": "Blue-1", "notes": "", "force": False})
    assert job.status == "failed", job_log(job)
    assert "key store could not be read" in job_log(job) or "key store could not be read" in (job.message or "")
    assert Drive.query.filter_by(name="Blue-1").first() is None or \
        not Drive.query.filter_by(name="Blue-1").first().fs_uuid


def test_key_routes_refuse_while_the_keystore_is_unreadable(app, client, initialized_drive, monkeypatch):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    _busy_keystore(monkeypatch, app)
    # Every slot would otherwise read as "old" and be removable.
    r = client.post(f"/api/drives/{d.id}/keys/remove", json={"slot": 1})
    assert r.status_code == 503
    assert client.post("/api/keys/recovery/new", json={}).status_code == 503
    assert client.post(f"/api/drives/{d.id}/encrypt", json={}).status_code in (409, 503)
    k = client.get(f"/api/drives/{d.id}/keys").get_json()
    assert k["keystore_problem"]


# ── #4: no second re-key while one is queued or running ──────────────────

def test_second_rekey_or_resume_is_refused_while_one_is_queued(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    assert client.post(f"/api/drives/{d.id}/rekey", json={"confirm": "Blue-1"}).status_code == 202
    r = client.post(f"/api/drives/{d.id}/rekey", json={"confirm": "Blue-1"})
    assert r.status_code == 409
    assert Job.query.filter_by(kind="rekey").count() == 1
    assert client.get(f"/api/drives/{d.id}/keys").get_json()["busy"] is True


# ── #1: a drive with an unfinished encryption / re-key is never the one to take ─

def test_take_never_suggests_a_drive_with_an_unfinished_rekey(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    night = date(2026, 12, 1)
    db.session.add(SourceNight(night=night, path=f"/x/{night}", valid=True, present=True, log_status="done"))
    db.session.add(DriveNight(drive_id=d.id, night=night, status="ok", origin="copied"))
    d.crypt_pending = "rekey"
    d.inserted_at = d.inserted_at - timedelta(hours=5) if d.inserted_at else None
    db.session.commit()
    dev = {"kind": "drive"}
    r = take._check(app, d, dev, night, False, set())
    assert not r["ok"] and "only headset's key" in r["reason"]
    assert "headset's key only" in client.get("/drives").get_data(as_text=True)


# ── #29 / #44: a scheduled encryption can be cancelled, a started one not ─

def test_scheduled_encryption_does_not_block_rotation_and_can_be_cancelled(app, client, initialized_drive):
    setup_keys(app, client)
    apply_settings(app, {"ENCRYPT_NEW_DRIVES": "false"})
    app.config["ENCRYPT_NEW_DRIVES"] = False
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    pull(app)
    r = client.post(f"/api/drives/{d.id}/encrypt", json={})
    assert r.status_code == 200
    d = db.session.get(Drive, d.id)
    assert d.crypt_pending == drive_keys.ENCRYPT_REQUESTED
    assert drive_keys.summarize(d)["state"] == "scheduled"
    assert drive_keys.crypt_in_progress() == []
    r = client.post(f"/api/drives/{d.id}/encrypt/cancel", json={})
    assert r.status_code == 200, r.get_json()
    assert db.session.get(Drive, d.id).crypt_pending is None


def test_scheduled_encryption_runs_on_insert(app, client, initialized_drive):
    setup_keys(app, client)
    apply_settings(app, {"ENCRYPT_NEW_DRIVES": "false"})
    app.config["ENCRYPT_NEW_DRIVES"] = False
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    pull(app)
    client.post(f"/api/drives/{d.id}/encrypt", json={})
    os.rename(sim_dir(app, ".blue-1-pulled"), sim_dir(app, "blue-1"))
    drive_manager.poll(app)
    done = run_queued(app)
    assert ("encrypt", "ok") in [(j.kind, j.status) for j in done], [job_log(j) for j in done]
    d = db.session.get(Drive, d.id)
    assert d.encrypted and d.crypt_pending is None


def test_started_rekey_cannot_be_cancelled(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    open(os.path.join(sim_dir(app, "blue-1"), "crypt_interrupt"), "w").close()
    client.post(f"/api/drives/{d.id}/rekey", json={"confirm": "Blue-1"})
    (job,) = run_queued(app)
    assert job.status == "failed" and db.session.get(Drive, d.id).crypt_pending == "rekey"
    r = client.post(f"/api/drives/{d.id}/encrypt/cancel", json={})
    assert r.status_code == 409 and "started" in r.get_json()["error"]
    pull(app)
    r = client.post(f"/api/drives/{d.id}/encrypt/cancel", json={})
    assert r.status_code == 409
    assert db.session.get(Drive, d.id).crypt_pending == "rekey"


def test_cancelled_rekey_job_keeps_it_pending(app, client, initialized_drive, monkeypatch):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    backend = get_backend(app)
    real = backend.reencrypt

    def reencrypt(dev, slot, cancel=None):
        assert callable(cancel)
        # The person presses Cancel while the re-key runs (it has started on the SSD).
        job = Job.query.filter_by(kind="rekey").one()
        jobs._cancel_flags.add(job.id)
        open(os.path.join(sim_dir(app, "blue-1"), "crypt_interrupt"), "w").close()
        try:
            return real(dev, slot, cancel=cancel)
        except DriveError:
            raise DriveError("cancelled; it resumes when started again")
    monkeypatch.setattr(backend, "reencrypt", reencrypt)
    client.post(f"/api/drives/{d.id}/rekey", json={"confirm": "Blue-1"})
    (job,) = run_queued(app)
    assert job.status == "cancelled", job_log(job)
    d = db.session.get(Drive, d.id)
    assert d.crypt_pending == "rekey" and d.crypt_error == "cancelled"


# ── #43 / #45: labels and wrongly typed JSON ─────────────────────────────

@pytest.mark.parametrize("url,body", [
    ("/api/keys/test", {"passphrase": 123, "drive_id": 1}),
    ("/api/keys/recovery/adopt", {"passphrase": ["x"]}),
    ("/api/keys/recovery/confirm", {"token": ["x"], "last_group": 5}),
    ("/api/keys/recovery/confirm", {"token": {"a": 1}, "last_group": "ABCD"}),
    ("/api/keys/recovery/cancel", {"token": ["x"]}),
])
def test_wrong_json_types_are_400_not_500(app, client, url, body):
    r = client.post(url, json=body)
    assert r.status_code in (200, 400), (url, r.status_code)


def test_key_labels_must_be_what_the_helper_accepts(app, client, initialized_drive):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    for label in (123, ["x"], "Jörg", "²"):
        r = client.post(f"/api/drives/{d.id}/keys/add", json={"label": label})
        assert r.status_code == 400, label
    r = client.post(f"/api/drives/{d.id}/keys/add", json={"label": "Dan's key"}).get_json()
    assert r["label"] == "Dans key"


def test_add_confirm_can_be_retried_after_a_helper_failure(app, client, initialized_drive, monkeypatch):
    setup_keys(app, client)
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    r = client.post(f"/api/drives/{d.id}/keys/add", json={"label": "Ann"}).get_json()
    backend = get_backend(app)
    real = backend.luks_add
    monkeypatch.setattr(backend, "luks_add", lambda *a, **k: (_ for _ in ()).throw(DriveError("helper busy")))
    body = {"token": r["token"], "last_group": r["passphrase"][-4:]}
    assert client.post(f"/api/drives/{d.id}/keys/add/confirm", json=body).status_code == 500
    monkeypatch.setattr(backend, "luks_add", real)
    c = client.post(f"/api/drives/{d.id}/keys/add/confirm", json=body)
    assert c.status_code == 200, c.get_json()


# ── #19: the drive page survives a failing drive_state ───────────────────

def test_drive_page_renders_when_the_track_record_fails(app, client, initialized_drive, monkeypatch):
    from app.services import usage
    d = initialized_drive("Blue-1")
    drive_manager.poll(app)
    monkeypatch.setattr(usage, "drive_record", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")))
    assert client.get(f"/drives/{d.id}").status_code == 200
    pull(app)
    db.session.expire_all()
    assert client.get(f"/drives/{d.id}").status_code == 200
    monkeypatch.setattr(usage, "away_seconds", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")))
    assert client.get(f"/drives/{d.id}").status_code == 200


# ── #46: a new address of this machine is trusted without a restart ─────

def test_guard_picks_up_a_new_local_address(app, monkeypatch):
    from app.routes import guard
    app.config["TRUSTED_HOSTS"] = "headset"
    monkeypatch.setattr(guard, "_local_addresses", lambda: {"localhost", "127.0.0.1", "::1"})
    t = guard._Trusted(guard._configured_hosts(app))
    assert "10.9.9.9" not in t
    monkeypatch.setattr(guard, "_local_addresses", lambda: {"localhost", "10.9.9.9"})
    monkeypatch.setattr(guard, "LOCAL_REFRESH_SECONDS", 0)
    assert "10.9.9.9" in t and "headset" in t
    assert "evil.example" not in t


# ── #11 / #16 / #36: CSV export limits and the TOC cache ─────────────────

def test_csv_export_over_its_time_limit_fails_instead_of_looking_complete(app, client, nights, monkeypatch):
    from app.routes import explore_api
    night = nights.days(1)[-1].isoformat()
    monkeypatch.setattr(explore_api, "CSV_MAX_SECONDS", 0)
    with pytest.raises(RuntimeError, match="cut off"):
        r = client.get(f"/api/explore/csv?night={night}&db=ProductionDatabase&schema=theater321"
                       "&table=Ticket%20Sales")
        r.get_data()
    # The slot was released: both explorer slots are free again.
    for _ in range(explore_api.EXPLORE_SLOTS):
        explore_api._take_slot()
    for _ in range(explore_api.EXPLORE_SLOTS):
        explore_api._slots.release()


def test_csv_export_bounds_each_socket_write(app, client, nights):
    from app.routes import explore_api

    class Sock:
        timeouts = []

        def settimeout(self, t):
            self.timeouts.append(t)
    night = nights.days(1)[-1].isoformat()
    sock = Sock()
    r = client.get(f"/api/explore/csv?night={night}&db=ProductionDatabase&schema=theater321"
                   "&table=Ticket%20Sales", environ_base={"gunicorn.socket": sock})
    assert r.status_code == 200
    r.get_data()
    assert sock.timeouts and all(0 < t <= explore_api.CSV_SEND_TIMEOUT for t in sock.timeouts)


def test_toc_cache_is_bounded_by_entries(monkeypatch, tmp_path, app):
    from app.routes import explore_api
    from app.services import pgtools
    explore_api.clear_toc_cache()
    monkeypatch.setattr(explore_api, "TOC_CACHE_MAX_ENTRIES", 10)
    monkeypatch.setattr(pgtools, "toc", lambda app, p: {"header": {}, "entries": [{}] * 6, "counts": {}})
    for i in range(3):
        f = tmp_path / f"{i}.dump"
        f.write_bytes(b"x")
        explore_api.cached_toc(app, str(f))
    assert len(explore_api._toc_cache) == 1
    explore_api.clear_toc_cache()
