"""ntfy: critical alerts only, sent to a local HTTP server standing in for ntfy."""
import base64
import json
import os
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import db
from app.models import AppSetting, Drive, DriveVisit, Event
from app.services import alerts, drive_manager, ntfy, usage
from app.services.events import event
from conftest import TODAY, apply_settings


@pytest.fixture
def ntfy_server():
    hits: list[dict] = []
    reply = {"body": b'{"id":"x","event":"message"}', "code": 200}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            u = urllib.parse.urlsplit(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            hits.append({"path": u.path, "query": dict(urllib.parse.parse_qsl(u.query)),
                         "body": self.rfile.read(n).decode("utf-8"),
                         "auth": self.headers.get("Authorization")})
            self.send_response(reply["code"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(reply["body"])

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield {"url": f"http://127.0.0.1:{srv.server_port}/backups-Xy7", "hits": hits, "reply": reply}
    finally:
        srv.shutdown()
        srv.server_close()


def titles(server):
    return [h["query"]["title"] for h in server["hits"]]


def test_send_builds_the_request(app, ntfy_server):
    assert ntfy.send(app, "t", "m") == (False, "no ntfy topic URL configured")
    apply_settings(app, {"NTFY_URL": ntfy_server["url"] + "?title=old&keep=1", "NTFY_TOKEN": "tk_abc"})
    ok, detail = ntfy.send(app, "Blue-1 SSD failing (SMART)", "replace it", "5", "rotating_light")
    assert ok, detail
    assert "backups-Xy7" not in detail, "the topic never shows up in messages"
    h = ntfy_server["hits"][-1]
    assert h["path"] == "/backups-Xy7"
    assert h["query"] == {"keep": "1", "title": "Blue-1 SSD failing (SMART)", "priority": "5",
                          "tags": "rotating_light"}
    assert h["body"].startswith("replace it") and "321Backup on " in h["body"]
    assert h["auth"] == "Bearer tk_abc"
    apply_settings(app, {"NTFY_TOKEN": "ops:pa ss"})
    ntfy.send(app, "t", "m")
    assert ntfy_server["hits"][-1]["auth"] == "Basic " + base64.b64encode(b"ops:pa ss").decode()


def test_send_errors_never_raise_and_show_on_the_banner(app, ntfy_server):
    apply_settings(app, {"NTFY_URL": ntfy_server["url"]})
    ntfy_server["reply"].update(code=403, body=b'{"code":40301,"error":"forbidden"}')
    ok, detail = ntfy.send(app, "t", "m")
    assert not ok and detail == "HTTP 403: forbidden"
    assert any(a.short == "ntfy unreachable" and not a.down and not a.notify for a in alerts.collect(app))
    ntfy_server["reply"].update(code=500, body=b"<html>internal page</html>")
    ok, detail = ntfy.send(app, "t", "m")
    assert detail == "HTTP 500", "other replies are never passed on"
    ntfy_server["reply"].update(code=200, body=b"{}")
    assert ntfy.send(app, "t", "m")[0] and ntfy.problem() is None
    apply_settings(app, {"NTFY_URL": "http://127.0.0.1:1/topic"})
    ok, detail = ntfy.send(app, "t", "m")
    assert not ok and "cannot reach" in detail


def test_problem_key_ignores_dates_and_durations():
    assert ntfy.problem_key("Blue-1 away for 15 days") == ntfy.problem_key("Blue-1 away for 16 days")
    assert ntfy.problem_key("Blue-1 away for 1 day") == ntfy.problem_key("Blue-1 away for 2 days")
    assert ntfy.problem_key("Blue-1 away for 15 days") != ntfy.problem_key("Blue-2 away for 15 days")
    assert (ntfy.problem_key("newest good source night 2026-12-01 is 31 h old")
            == ntfy.problem_key("newest good source night 2026-12-02 is 55 h old"))


def _fail_smart(drive):
    drive.smart_verdict, drive.smart_passed, drive.smart_summary = "fail", False, "reallocated sectors rising"
    db.session.commit()


def test_problem_sent_once_confirmed_reminded_and_resolved(app, ntfy_server, initialized_drive, monkeypatch):
    # Only the drive's SMART failure: hide the "no source night" problems of an empty test setup.
    monkeypatch.setattr("app.services.kuma.core_problems", lambda app: ([], []))
    apply_settings(app, {"NTFY_URL": ntfy_server["url"], "NTFY_REPEAT_HOURS": "6"})
    d = initialized_drive("Blue-1")
    t0 = datetime.utcnow()
    assert ntfy.check(app, t0)["sent"] == 0 and not ntfy_server["hits"]
    _fail_smart(d)
    assert ntfy.check(app, t0)["sent"] == 0, "seen once: not sent yet"
    assert ntfy.check(app, t0 + timedelta(minutes=1))["sent"] == 1
    assert titles(ntfy_server) == ["Blue-1 SSD failing (SMART)"]
    assert ntfy_server["hits"][0]["query"]["priority"] == "4"
    assert "reallocated sectors rising" in ntfy_server["hits"][0]["body"]
    assert ntfy.check(app, t0 + timedelta(minutes=2))["sent"] == 0, "not again"

    # A restart keeps what was sent.
    ntfy.reset_state()
    assert ntfy.check(app, t0 + timedelta(minutes=3))["sent"] == 0
    assert ntfy.check(app, t0 + timedelta(hours=6, minutes=2))["sent"] == 1
    assert titles(ntfy_server)[-1] == "Still: Blue-1 SSD failing (SMART)"

    d.smart_verdict = "ok"
    db.session.commit()
    assert ntfy.check(app, t0 + timedelta(hours=7))["resolved"] == 0, "gone once: not resolved yet"
    assert ntfy.check(app, t0 + timedelta(hours=7, minutes=1))["resolved"] == 1
    assert titles(ntfy_server)[-1] == "Resolved: Blue-1 SSD failing (SMART)"
    assert ntfy_server["hits"][-1]["query"]["priority"] == "2"
    assert json.loads(db.session.get(AppSetting, ntfy.STATE_KEY).value) == {}


def test_a_problem_that_fixes_itself_within_a_minute_is_not_sent(app, ntfy_server, initialized_drive, monkeypatch):
    monkeypatch.setattr("app.services.kuma.core_problems", lambda app: ([], []))
    apply_settings(app, {"NTFY_URL": ntfy_server["url"]})
    d = initialized_drive("Blue-1")
    _fail_smart(d)
    ntfy.check(app)
    d.smart_verdict = "ok"
    db.session.commit()
    ntfy.check(app)
    _fail_smart(d)
    ntfy.check(app)
    assert not ntfy_server["hits"]


def test_failed_send_is_retried_at_the_next_check(app, ntfy_server, monkeypatch):
    monkeypatch.setattr("app.services.kuma.core_problems", lambda app: (["last sync failed (Blue-1)"], []))
    apply_settings(app, {"NTFY_URL": ntfy_server["url"]})
    ntfy.check(app)
    ntfy_server["reply"]["code"] = 502
    assert ntfy.check(app)["failed"] == 1
    ntfy_server["reply"]["code"] = 200
    assert ntfy.check(app)["sent"] == 1
    assert titles(ntfy_server)[-1] == "last sync failed (Blue-1)"
    assert ntfy_server["hits"][-1]["body"].startswith("Last sync failed (Blue-1).")


def test_a_burst_is_summed_up(app, ntfy_server, monkeypatch):
    many = [f"problem {c}" for c in "abcdefg"]
    monkeypatch.setattr("app.services.kuma.core_problems", lambda app: (list(many), []))
    apply_settings(app, {"NTFY_URL": ntfy_server["url"]})
    ntfy.check(app)
    assert ntfy.check(app)["sent"] == 7
    assert len(ntfy_server["hits"]) == ntfy.MAX_PER_CHECK
    assert titles(ntfy_server)[-1] == "4 more 321Backup problems"
    assert "• problem g" in ntfy_server["hits"][-1]["body"]


def test_normal_warnings_stay_in_syslog(app, ntfy_server, initialized_drive, monkeypatch):
    monkeypatch.setattr("app.services.kuma.core_problems", lambda app: ([], []))
    apply_settings(app, {"NTFY_URL": ntfy_server["url"]})
    d = initialized_drive("Blue-1")
    d.smart_verdict, d.smart_summary = "warn", "running warm"
    db.session.commit()
    ntfy.check(app)
    ntfy.check(app)
    assert not ntfy_server["hits"]


def test_one_off_error_events_are_sent_at_once(app, ntfy_server):
    apply_settings(app, {"NTFY_URL": ntfy_server["url"]})
    event("ERROR", "JOB_SCRUB", "a job step", persist=False)          # not one of its codes
    event("WARNING", "RESTORE_ROLLBACK_FAILED", "warning level")       # not an error
    event("ERROR", "RESTORE_ROLLBACK_FAILED", "could not put mydb back", db="mydb")
    deadline = time.monotonic() + 5
    while not ntfy_server["hits"] and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.2)
    assert titles(ntfy_server) == ["321Backup error: restore rollback failed"]
    assert "could not put mydb back" in ntfy_server["hits"][0]["body"]


def test_nothing_is_sent_while_off(app, ntfy_server, monkeypatch):
    monkeypatch.setattr("app.services.kuma.core_problems", lambda app: (["last sync failed (Blue-1)"], []))
    ntfy.check(app)
    ntfy.check(app)
    event("ERROR", "JOB_LOST", "x")
    time.sleep(0.2)
    assert not ntfy_server["hits"]


# ── Off-site rotation ────────────────────────────────────────────────────

def _pull(app, key):
    root = app.config["SIM_DRIVE_ROOT"]
    os.rename(os.path.join(root, key), os.path.join(root, "." + key + "-pulled"))
    drive_manager.poll(app)


def test_offsite_copy_too_old_warns_and_is_sent(app, ntfy_server, nights, initialized_drive, monkeypatch):
    from conftest import run_job
    nights.add(TODAY)
    a = initialized_drive("Blue-1")
    initialized_drive("Blue-2")
    for d in (a,):
        assert run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id}).status == "ok"
    drive_manager.poll(app)
    assert usage.offsite_problem(app) is None, "both just arrived"

    # Both have been in the dock for ten days: nothing is off-site.
    ten_days_ago = datetime.utcnow() - timedelta(days=10)
    for d in Drive.query.all():
        d.inserted_at = d.first_seen = ten_days_ago
    db.session.commit()
    short, msg = usage.offsite_problem(app)
    assert short == "no drive off-site" and "10 days" in msg and "Which drive do I take?" in msg

    # Blue-1 goes off-site with today's night: fine.
    _pull(app, "blue-1")
    assert usage.offsite_problem(app) is None
    # ... and stays there while the nights move on.
    monkeypatch.setattr(usage, "datetime", _FakeNow(datetime.now() + timedelta(days=9)))
    short, msg = usage.offsite_problem(app)
    assert short == "off-site copy 9 days old" and TODAY.isoformat() in msg
    found = [x for x in alerts.collect(app) if x.short == short]
    assert found and found[0].notify and not found[0].down

    monkeypatch.setattr("app.services.kuma.core_problems", lambda app: ([], []))
    apply_settings(app, {"NTFY_URL": ntfy_server["url"]})
    ntfy.check(app)
    ntfy.check(app)
    assert "off-site copy 9 days old" in titles(ntfy_server)

    apply_settings(app, {"OFFSITE_WARN_DAYS": "0"})
    assert usage.offsite_problem(app) is None


def test_offsite_needs_two_drives(app, initialized_drive):
    d = initialized_drive("Blue-1")
    d.inserted_at = d.first_seen = datetime.utcnow() - timedelta(days=60)
    db.session.commit()
    assert usage.offsite_problem(app) is None


class _FakeNow:
    """Stands in for usage.datetime with a later now() (utcnow too)."""

    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now

    def utcnow(self):
        return self._now

    def __getattr__(self, name):
        return getattr(datetime, name)


# ── Settings page / API ──────────────────────────────────────────────────

def test_test_button_and_destination_change(app, client, ntfy_server):
    r = client.post("/api/settings/ntfy/test", json={})
    assert r.get_json() == {"ok": False, "message": "No ntfy topic URL is configured."}
    r = client.put("/api/settings", json={"NTFY_URL": ntfy_server["url"], "NTFY_TOKEN": "tk_first"})
    assert r.status_code == 200, r.get_json()
    ev = Event.query.filter_by(code="ALERT_DESTINATION_CHANGED").one()
    assert "backups-Xy7" not in ev.message and "127.0.0.1" in ev.message
    r = client.post("/api/settings/ntfy/test", json={})
    assert r.get_json()["ok"] is True
    assert titles(ntfy_server) == ["321Backup test notification"]
    assert ntfy_server["hits"][0]["auth"] == "Bearer tk_first"
    rows = {s["key"]: s["value"] for s in client.get("/api/settings").get_json()}
    assert rows["NTFY_URL"] == "***" and rows["NTFY_TOKEN"] == "***"
    assert b"backups-Xy7" not in client.get("/settings").data
    assert b"btn-ntfy-test" in client.get("/settings").data

    # Another topic on the same server keeps the token; another server drops it.
    client.put("/api/settings", json={"NTFY_URL": ntfy_server["url"] + "-2"})
    assert app.config["NTFY_TOKEN"] == "tk_first"
    client.put("/api/settings", json={"NTFY_URL": "https://ntfy.example.org/elsewhere"})
    assert app.config["NTFY_TOKEN"] == ""
    client.put("/api/settings", json={"NTFY_URL": "https://ntfy.other.org/t", "NTFY_TOKEN": "tk_new"})
    assert app.config["NTFY_TOKEN"] == "tk_new"

    for bad in ("file:///etc/passwd", "https://ntfy.sh/", "https://ntfy.sh"):
        assert client.put("/api/settings", json={"NTFY_URL": bad}).status_code == 400, bad
