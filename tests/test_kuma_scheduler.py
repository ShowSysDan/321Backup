"""Uptime Kuma pushes to a local HTTP server; scheduler wiring."""
import json
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.models import Job
from app.services import kuma, scheduler
from conftest import TODAY, apply_settings, run_job


@pytest.fixture
def kuma_server():
    hits: list[dict] = []
    reply = {"body": b'{"ok":true}', "code": 200}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            hits.append({"path": u.path, "query": dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True)),
                         "ua": self.headers.get("User-Agent")})
            self.send_response(reply["code"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(reply["body"])

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield {"url": f"http://127.0.0.1:{srv.server_port}/api/push/T0kEn", "hits": hits, "reply": reply}
    finally:
        srv.shutdown()
        srv.server_close()


def test_push_builds_query(app, kuma_server):
    apply_settings(app, {"KUMA_PUSH_URL": kuma_server["url"] + "?status=up&msg=OK&ping=&keep=1"})
    ok, detail = kuma.push(app, "down", "sync #3 failed:\n  no space", ping_ms=12.4)
    assert ok, detail
    assert "T0kEn" not in detail, "the token never shows up in messages"
    h = kuma_server["hits"][-1]
    assert h["path"] == "/api/push/T0kEn"
    assert h["query"] == {"keep": "1", "status": "down", "msg": "sync #3 failed: no space", "ping": "12"}
    assert h["ua"].startswith("321Backup/")


def test_push_errors_never_raise(app, kuma_server):
    assert kuma.push(app, "up", "x") == (False, "no Uptime Kuma push URL configured")
    apply_settings(app, {"KUMA_PUSH_URL": kuma_server["url"]})
    kuma_server["reply"].update(body=b'{"ok":false,"msg":"Monitor not found or not active."}', code=404)
    ok, detail = kuma.push(app, "up", "x")
    assert not ok and "Monitor not found" in detail
    kuma_server["reply"].update(body=b'{"ok":false,"msg":"nope"}', code=200)
    assert kuma.push(app, "up", "x")[0] is False
    apply_settings(app, {"KUMA_PUSH_URL": "http://127.0.0.1:1/api/push/x"})
    ok, detail = kuma.push(app, "up", "x")
    assert not ok and "cannot reach" in detail


def test_job_end_pushes_status(app, kuma_server, nights, initialized_drive):
    apply_settings(app, {"KUMA_PUSH_URL": kuma_server["url"]})
    d = initialized_drive("Blue-1")
    job = run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id})
    assert job.status == "skipped"            # nothing on headset
    h = kuma_server["hits"][-1]["query"]
    # R3: a job push carries overall health — a skipped sync must not report UP while
    # there is nothing to back up.
    assert h["status"] == "down" and "no source nights" in h["msg"]
    assert h["msg"].endswith(f"sync #{job.id} skipped")
    nights.add(TODAY, pad_bytes=900_000)
    small = initialized_drive("Tiny", size_bytes=400_000)
    job = run_job(app, "sync", "sync.run_sync", drive_id=small.id, params={"drive_id": small.id})
    assert job.status == "failed"
    assert kuma_server["hits"][-1]["query"]["status"] == "down"


def test_health_and_heartbeat(app, kuma_server, nights, initialized_drive):
    ok, msg = kuma.health(app)
    assert not ok and "no source nights" in msg
    assert kuma.heartbeat(app) == (False, "no Uptime Kuma push URL configured")
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id})
    ok, msg = kuma.health(app)
    assert ok and f"newest copy {TODAY.isoformat()}" in msg, msg
    apply_settings(app, {"KUMA_PUSH_URL": kuma_server["url"]})
    assert kuma.heartbeat(app)[0]
    assert kuma_server["hits"][-1]["query"]["status"] == "up"
    res = kuma.test_push(app)
    assert res["ok"] and res["status"] == "up" and kuma_server["hits"][-1]["query"]["msg"].startswith("test: OK")


@pytest.fixture
def running_scheduler(app):
    s = scheduler.init_scheduler(app)
    try:
        yield s
    finally:
        s.shutdown(wait=True)
        scheduler._scheduler = None


def test_scheduler_jobs_and_reschedule(app, running_scheduler):
    runs = scheduler.next_runs()
    assert set(runs) >= {"drive_poll", "daily_sync", "weekly_verify", "kuma_heartbeat", "events_trim"}
    nxt = datetime.fromisoformat(runs["daily_sync"])
    assert nxt.tzinfo is not None and (nxt.hour, nxt.minute) == (3, 30)
    apply_settings(app, {"DAILY_SYNC_TIME": "04:45", "VERIFY_ENABLED": "false"})
    scheduler.reschedule(app)
    runs = scheduler.next_runs()
    assert datetime.fromisoformat(runs["daily_sync"]).strftime("%H:%M") == "04:45"
    assert runs["weekly_verify"] is None


def test_schedule_once_fires(app, running_scheduler):
    fired = threading.Event()
    seen = []

    def task(x):
        from flask import has_app_context
        seen.append((x, has_app_context()))
        fired.set()
    jid = scheduler.schedule_once(app, datetime.now(timezone.utc) + timedelta(milliseconds=200), task, [7])
    assert fired.wait(10)
    assert seen == [(7, True)]
    # Let APScheduler drop the finished one-off job before the fixture shuts it down
    # (otherwise its thread races the shutdown and logs a JobLookupError).
    for _ in range(100):
        if running_scheduler.get_job(jid) is None:
            break
        time.sleep(0.02)


def test_schedule_once_requires_running_scheduler(app):
    with pytest.raises(RuntimeError):
        scheduler.schedule_once(app, datetime.now(timezone.utc), print, [])


def test_daily_sync_and_weekly_verify_queue_jobs(app, initialized_drive):
    d = initialized_drive("Blue-1")
    scheduler.daily_sync(app)
    kinds = {(j.kind, j.drive_id, j.trigger) for j in Job.query.filter_by(status="queued").all()}
    assert ("source_check", None, "schedule") in kinds and ("sync", d.id, "schedule") in kinds
    scheduler.weekly_verify(app)
    assert Job.query.filter_by(kind="verify_restore", trigger="schedule").count() == 1
    apply_settings(app, {"VERIFY_ENABLED": "false"})
    Job.query.filter_by(kind="verify_restore").delete()
    scheduler.weekly_verify(app)
    assert Job.query.filter_by(kind="verify_restore").count() == 0


def test_job_push_follows_health_not_job_status(app, kuma_server, nights, initialized_drive):
    """R3: a healthy system stays UP after a failed manual job of a kind health() does
    not track, and a skipped sync cannot report UP while health is DOWN."""
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    assert run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id}).status == "ok"
    apply_settings(app, {"KUMA_PUSH_URL": kuma_server["url"]})
    bad = run_job(app, "restore", "restore.run_restore",
                  params={"source": "elsewhere", "night": TODAY.isoformat()})
    assert bad.status == "failed"
    h = kuma_server["hits"][-1]["query"]
    assert h["status"] == "up" and f"restore #{bad.id} failed" in h["msg"]

    nights.add(TODAY + timedelta(days=1), status="failed")       # tonight's refresh broke
    job = run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id})
    assert job.status == "skipped"
    assert kuma_server["hits"][-1]["query"]["status"] == "down"


def test_health_reports_corrupt_copies_and_clears_after_resync(app, nights, initialized_drive):
    """R4: a corrupt copy found by a scrub keeps health DOWN until a sync replaces it."""
    import os
    from app import db
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    assert run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id}).status == "ok"
    dump = os.path.join(app.config["SIM_DRIVE_ROOT"], "blue-1", "fs", "321backup", "nights",
                        TODAY.isoformat(), "wikijs.dump")
    with open(dump, "r+b") as fh:
        fh.seek(300)
        b = fh.read(1)
        fh.seek(300)
        fh.write(bytes([b[0] ^ 0xFF]))
    scrub = run_job(app, "scrub", "scrub.run_scrub", drive_id=d.id, params={"drive_id": d.id, "nights": None})
    assert scrub.status == "failed"
    ok, msg = kuma.health(app)
    assert not ok and "corrupt copy: Blue-1" in msg and "last scrub failed (Blue-1)" in msg
    assert run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id}).status == "warning"
    db.session.expire_all()
    ok, msg = kuma.health(app)
    assert ok, msg


def test_failed_daily_sync_clears_after_a_good_sync(app, nights, initialized_drive):
    """R5: a failed scheduled sync stops counting once that drive has synced fine."""
    from app import db
    from app.services import jobs
    nights.add(TODAY)
    d = initialized_drive("Blue-1")
    job = jobs.submit("sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id},
                      trigger="schedule", dedupe=False)
    jobs.run_job_now(app, job.id)
    db.session.expire_all()
    row = db.session.get(Job, job.id)
    row.status = "failed"                      # e.g. the drive was pulled mid-copy
    db.session.commit()
    ok, msg = kuma.health(app)
    assert not ok and "last daily sync failed (Blue-1)" in msg
    again = run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id})
    assert again.status == "skipped"           # already up to date (insert/manual sync)
    ok, msg = kuma.health(app)
    assert ok, msg


def test_night_being_checked_is_not_down(app, kuma_server, nights, initialized_drive, monkeypatch):
    """A new night is catalogued before its (slow) check runs. A heartbeat in that window
    must not report it as invalid: Kuma went DOWN for a minute after every 03:30 sync."""
    from app import db
    from app.models import SourceNight
    from app.services import source
    # As at 03:30, whatever the time of the test run.
    monkeypatch.setattr(kuma, "_night_age_hours", lambda night: (TODAY - night).days * 24 + 1.5)
    nights.add(TODAY - timedelta(days=1))
    d = initialized_drive("Blue-1")
    assert run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id}).status == "ok"
    apply_settings(app, {"KUMA_PUSH_URL": kuma_server["url"]})
    nights.add(TODAY)

    during = []
    real = source._check_night

    def slow_check(*a, **kw):
        during.append(kuma.health(app))
        kuma.heartbeat(app)
        return real(*a, **kw)
    monkeypatch.setattr(source, "_check_night", slow_check)
    source.scan(app)
    assert len(during) == 1 and during[0][0], during
    assert f"checking {TODAY.isoformat()}" in during[0][1]
    assert kuma_server["hits"][-1]["query"]["status"] == "up"
    ok, msg = kuma.health(app)
    assert ok and f"source {TODAY.isoformat()}" in msg, msg

    # Still DOWN at once for what is already known to be bad...
    row = SourceNight.query.filter_by(night=TODAY).one()
    row.valid, row.checked_at, row.log_status = False, None, "failed"
    db.session.commit()
    ok, msg = kuma.health(app)
    assert not ok and f"newest source night {TODAY.isoformat()}" in msg
    # ...and for a night whose check finished and found a problem.
    row.log_status, row.checked_at = "done", datetime.utcnow()
    db.session.commit()
    ok, msg = kuma.health(app)
    assert not ok and f"newest source night {TODAY.isoformat()} invalid" in msg


def test_crashed_check_is_down_at_once(app, nights, initialized_drive, monkeypatch):
    """Only a check that really runs is "checking": one that broke off is reported."""
    from app.services import source
    monkeypatch.setattr(kuma, "_night_age_hours", lambda night: (TODAY - night).days * 24 + 1.5)
    nights.add(TODAY - timedelta(days=1))
    d = initialized_drive("Blue-1")
    assert run_job(app, "sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id}).status == "ok"
    nights.add(TODAY)

    def broken(*a, **kw):
        assert source.checking_nights() == {TODAY}
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(source, "_check_night", broken)
    with pytest.raises(OSError):
        source.scan(app)
    assert not source.checking_nights()
    ok, msg = kuma.health(app)
    assert not ok and f"newest source night {TODAY.isoformat()} invalid" in msg
