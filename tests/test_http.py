"""HTTP surface through the Flask test client: pages, JSON API, explorer, CSRF guard."""
import csv
import io
import os
import shutil

import pytest

from app import db
from app.models import Drive, Job
from app.services import drive_manager, jobs
from conftest import TODAY, apply_settings, job_log, run_job

PAGES = ["/", "/drives", "/nights", "/restore", "/verify", "/jobs", "/settings"]


def post(client, url, body=None):
    return client.post(url, json=body if body is not None else {})


def run_queued(app):
    for j in Job.query.filter_by(status="queued").order_by(Job.id).all():
        jobs.run_job_now(app, j.id)
    db.session.expire_all()


@pytest.fixture
def populated(app, nights, initialized_drive, sim_drive):
    """One synced drive, one blank device, two valid nights on headset, a finished job."""
    days = nights.days(2)
    d = initialized_drive("Blue-1")
    job = run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id})
    assert job.status == "ok", job_log(job)
    run_queued(app)          # the first scrub the sync queued, as the worker would
    sim_drive("blank-x", 64 * 1024 ** 2, model='Evil <script>alert(1)</script>')
    drive_manager.poll(app)
    return {"drive": d, "days": days, "job": job}


def test_all_pages_with_drives(client, populated):
    d, days, job = populated["drive"], populated["days"], populated["job"]
    urls = PAGES + [f"/drives/{d.id}", f"/nights/{days[-1].isoformat()}",
                    f"/nights/{days[-1].isoformat()}?drive={d.id}", f"/jobs/{job.id}"]
    for url in urls:
        r = client.get(url)
        assert r.status_code == 200, url
        assert b"<script>alert(1)</script>" not in r.data, f"unescaped device model on {url}"
    assert client.get("/drives/9999").status_code == 404
    assert client.get("/jobs/9999").status_code == 404
    assert client.get("/nights/2001-01-01").status_code == 404
    assert client.get("/nights/not-a-date").status_code == 404


def test_pages_when_source_missing_and_postgres_down(app, client, sim_drive):
    shutil.rmtree(app.config["SOURCE_ROOT"])
    os.remove(app.config["REFRESH_LOG"]) if os.path.exists(app.config["REFRESH_LOG"]) else None
    sim_drive("blank-y")
    drive_manager.poll(app)
    for url in PAGES:
        assert client.get(url).status_code == 200, url
    for url in ("/api/status", "/api/devices", "/api/drives", "/api/nights", "/api/jobs", "/api/verify",
                "/api/events", "/api/settings", "/api/hold"):
        r = client.get(url)
        assert r.status_code == 200, url
        assert r.is_json
    status = client.get("/api/status").get_json()
    assert isinstance(status, dict)


def test_csrf_guard(client, populated):
    d = populated["drive"]
    for url in (f"/api/drives/{d.id}/sync", "/api/source/check", "/api/hold", "/api/verify/run"):
        r = client.post(url, data={"on": "true"})
        assert r.status_code == 415, url
        r = client.post(url, data='{"on": true}', content_type="text/plain")
        assert r.status_code == 415, url
    assert client.put("/api/settings", data="RESERVE_PERCENT=5").status_code == 415
    assert client.patch(f"/api/drives/{d.id}", data="name=x").status_code == 415
    assert client.delete(f"/api/drives/{d.id}").status_code == 415
    assert Job.query.filter(Job.kind == "sync", Job.status == "queued").count() <= 1


def test_initialize_sync_cancel_via_api(app, client, nights, sim_drive):
    nights.add(TODAY)
    sim_drive("fresh", 128 * 1024 ** 2)
    drive_manager.poll(app)
    devs = client.get("/api/devices").get_json()["devices"]
    assert [x["kind"] for x in devs] == ["blank"]
    r = post(client, "/api/devices/initialize", {"device_key": "fresh", "name": "Red-2", "confirm": "Red-1"})
    assert r.status_code == 400
    r = post(client, "/api/devices/initialize", {"device_key": "fresh", "name": "Red-2", "confirm": "Red-2"})
    assert r.status_code == 202, r.get_json()
    run_queued(app)
    drives = client.get("/api/drives").get_json()["drives"]
    assert [x["name"] for x in drives] == ["Red-2"]
    did = drives[0]["id"]

    r = post(client, f"/api/drives/{did}/sync")
    assert r.status_code == 202
    jid = r.get_json()["job"]["id"]
    run_queued(app)
    j = client.get(f"/api/jobs/{jid}").get_json()
    assert j["job"]["status"] == "ok" and any("copied and verified" in x["message"] for x in j["log"])
    more = client.get(f"/api/jobs/{jid}?after_log_id={j['last_log_id']}").get_json()
    assert more["log"] == []
    detail = client.get(f"/api/drives/{did}").get_json()["drive"]
    assert [n["night"] for n in detail["nights"]] == [TODAY.isoformat()]

    r = post(client, f"/api/drives/{did}/scrub")
    jid = r.get_json()["job"]["id"]
    assert post(client, f"/api/jobs/{jid}/cancel").status_code == 200
    assert client.get(f"/api/jobs/{jid}").get_json()["job"]["status"] == "cancelled"
    assert post(client, f"/api/jobs/{jid}/cancel").status_code == 409

    r = client.patch(f"/api/drives/{did}", json={"name": "bad name!"})
    assert r.status_code == 400
    r = client.patch(f"/api/drives/{did}", json={"name": "Red-3", "notes": "<b>bold</b>"})
    assert r.status_code == 200
    page = client.get(f"/drives/{did}").data
    assert b"<b>bold</b>" not in page
    assert client.delete(f"/api/drives/{did}", json={}).status_code == 409, "present drives cannot be forgotten"


def test_explore_headset_and_drive(client, populated):
    d, night = populated["drive"], populated["days"][-1].isoformat()
    for q in ("", f"&drive_id={d.id}"):
        files = client.get(f"/api/explore/files?night={night}{q}")
        assert files.status_code == 200
        names = {f["name"] for f in files.get_json()["files"]}
        assert {"ProductionDatabase.dump", "wikijs.dump", "globals.sql"} <= names
        t = client.get(f"/api/explore/toc?night={night}&db=ProductionDatabase{q}")
        assert t.status_code == 200, t.get_json()
        body = t.get_json()
        assert body["header"]["dbname"] == "ProductionDatabase"
        assert body["source"] == ("drive" if q else "headset")
        tree = {s["schema"]: s for s in body["tree"]}
        tables = {o["name"]: o for o in tree["theater321"]["objects"]["TABLE"]}
        assert tables["Ticket Sales"]["has_data"] and "VIEW" in tree["theater321"]["objects"]
        r = client.get(f"/api/explore/csv?night={night}&db=ProductionDatabase&schema=theater321"
                       f"&table=Ticket%20Sales{q}")
        assert r.status_code == 200
        assert r.mimetype == "text/csv"
        assert "attachment" in r.headers["Content-Disposition"]
        rows = list(csv.reader(io.StringIO(r.get_data(as_text=True))))
        assert rows[0][:2] == ["id", "customer_id"] and len(rows) == 1 + 715
    assert not drive_manager.is_mounted(d), "drive unmounted after streaming"
    bad = [
        f"/api/explore/toc?night=bad&db=ProductionDatabase",
        f"/api/explore/toc?night={night}&db=../etc",
        f"/api/explore/toc?night={night}&db=nope",
        f"/api/explore/csv?night={night}&db=ProductionDatabase&schema=theater321&table=nope",
        f"/api/explore/csv?night={night}&db=ProductionDatabase&schema=x;drop&table=y",
        f"/api/explore/toc?night={night}&db=ProductionDatabase&drive_id=999",
    ]
    for url in bad:
        r = client.get(url)
        assert 400 <= r.status_code < 500, url
        assert r.is_json and "error" in r.get_json()


def test_explore_drive_busy_is_409(app, client, populated):
    d, night = populated["drive"], populated["days"][-1].isoformat()
    jobs.submit("scrub", "scrub.run_scrub", drive_id=d.id, params={"drive_id": d.id, "nights": None})
    r = client.get(f"/api/explore/toc?night={night}&db=wikijs&drive_id={d.id}")
    assert r.status_code == 409


def test_settings_api(app, client):
    rows = client.get("/api/settings").get_json()
    assert any(s["key"] == "RESERVE_PERCENT" for s in rows)
    r = client.put("/api/settings", json={"RESERVE_PERCENT": "20", "DAILY_SYNC_TIME": "25:00"})
    body = r.get_json()
    assert r.status_code == 200 and "RESERVE_PERCENT" in body["updated"] and body["errors"]
    assert app.config["RESERVE_PERCENT"] == 20
    assert client.put("/api/settings", json={"DAILY_SYNC_TIME": "nope"}).status_code == 400
    apply_settings(app, {"KUMA_PUSH_URL": "http://kuma.invalid/api/push/Zq9TokenXy"})
    listed = {s["key"]: s["value"] for s in client.get("/api/settings").get_json()}
    assert listed["KUMA_PUSH_URL"] == "***"
    client.put("/api/settings", json={"KUMA_PUSH_URL": "***"})
    assert app.config["KUMA_PUSH_URL"].endswith("Zq9TokenXy"), "masked value leaves it unchanged"
    assert b"Zq9TokenXy" not in client.get("/settings").data
    r = post(client, "/api/settings/syslog/test")
    assert r.status_code == 200 and r.get_json()["sent"] is False


def test_hold_and_restore_validation(app, client, populated):
    r = post(client, "/api/hold", {"on": True, "reason": "testing"})
    assert r.status_code == 200 and r.get_json()["on"] is True
    assert client.get("/api/hold").get_json()["reason"] == "testing"
    assert post(client, "/api/hold", {"on": False}).get_json()["on"] is False
    night = populated["days"][-1].isoformat()
    assert post(client, "/api/restore", {"source": "x", "night": night}).status_code == 400
    assert post(client, "/api/restore", {"source": "headset", "night": night, "mode": "replace"}).status_code == 400
    assert post(client, "/api/restore", {"source": "headset", "night": "2001-01-01"}).status_code == 409
    assert post(client, "/api/restore", {"source": "headset", "night": night,
                                         "databases": ["a;b"]}).status_code == 400
    r = post(client, "/api/restore", {"source": "headset", "night": night, "databases": ["wikijs"]})
    assert r.status_code == 202 and r.get_json()["job"]["kind"] == "restore"


def test_unknown_api_is_json_404(client):
    r = client.get("/api/nope")
    assert r.status_code == 404 and r.is_json


def test_initialize_foreign_disk_needs_force_and_device_confirmation(app, client, sim_drive):
    sim_drive("usbhdd", 128 * 1024 ** 2, fstype="ntfs")
    drive_manager.poll(app)
    (dev,) = client.get("/api/devices").get_json()["devices"]
    assert dev["kind"] == "foreign"
    base = {"device_key": "usbhdd", "name": "Red-3", "confirm": "Red-3"}
    assert post(client, "/api/devices/initialize", base).status_code == 409
    r = post(client, "/api/devices/initialize", dict(base, force=True, confirm_device="wrong"))
    assert r.status_code == 400 and "usbhdd" in r.get_json()["error"]
    r = post(client, "/api/devices/initialize", dict(base, force=True, confirm_device="usbhdd"))
    assert r.status_code == 202, r.get_json()
    params = Job.query.filter_by(kind="initialize").one().params_dict
    assert params["expect"]["kind"] == "foreign" and params["expect"]["serial"] == "usbhdd"


def test_queued_initialize_refuses_a_swapped_device(app, client, sim_drive):
    """The device behind a key changed between confirmation and the job running
    (SSD swapped, /dev node reused): nothing is erased."""
    import os
    d = sim_drive("bay2", 128 * 1024 ** 2)
    drive_manager.poll(app)
    r = post(client, "/api/devices/initialize", {"device_key": "bay2", "name": "Red-4", "confirm": "Red-4"})
    assert r.status_code == 202, r.get_json()
    # Meanwhile someone put a disk with data in that bay.
    with open(os.path.join(d, "fstype"), "w") as fh:
        fh.write("xfs")
    os.makedirs(os.path.join(d, "fs"), exist_ok=True)
    with open(os.path.join(d, "fs", "precious.dat"), "w") as fh:
        fh.write("keep me")
    run_queued(app)
    job = Job.query.filter_by(kind="initialize").one()
    assert job.status == "failed" and "not the device that was confirmed" in job.summary
    assert os.path.exists(os.path.join(d, "fs", "precious.dat"))
    assert Drive.query.count() == 0


def test_guard_rejects_untrusted_host_and_cross_site(client):
    assert client.get("/api/status").status_code == 200
    r = client.get("/api/status", headers={"Host": "evil.example.com"})
    assert r.status_code == 400, "DNS rebinding: unknown Host header"
    r = client.post("/api/hold", json={"on": False}, headers={"Host": "evil.example.com"})
    assert r.status_code == 400
    r = client.get("/api/explore/csv?night=2026-12-01&db=x&schema=a&table=b&drive_id=1",
                   headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    r = client.post("/api/source/check", json={}, headers={"Origin": "http://evil.example.com"})
    assert r.status_code == 403
    r = client.post("/api/source/check", json={}, headers={"Origin": "http://localhost:5321"})
    assert r.status_code == 202


def test_guard_trusted_hosts_setting(app):
    from app.routes import guard
    app.config["TRUSTED_HOSTS"] = "headset, 10.201.2.103"
    hosts = guard.trusted_hosts(app)
    assert {"headset", "10.201.2.103", "localhost"} <= hosts
    app.config["TRUSTED_HOSTS"] = "*"
    assert guard.trusted_hosts(app) is None
    assert guard._host_only("[::1]:5321") == "::1" and guard._host_only("Headset:5321") == "headset"
