"""Settings validation, syslog framing + a real UDP/TCP round trip, event formatting."""
import logging
import re
import socket
import threading
from datetime import datetime, timezone

import pytest

from app.services import events
from app.services.settings_service import SCHEMA_MAP, update_setting, validate
from app.services.syslog_service import apply_syslog_config, build_frame, send_test_message
from conftest import apply_settings


# ── settings ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key,raw,ok,cleaned", [
    ("RESERVE_PERCENT", "10", True, "10"),
    ("RESERVE_PERCENT", " 0 ", True, "0"),
    ("RESERVE_PERCENT", "50", True, "50"),
    ("RESERVE_PERCENT", "51", False, None),
    ("RESERVE_PERCENT", "-1", False, None),
    ("RESERVE_PERCENT", "ten", False, None),
    ("DAILY_SYNC_TIME", "03:30", True, "03:30"),
    ("DAILY_SYNC_TIME", "3:30", False, None),
    ("DAILY_SYNC_TIME", "24:00", False, None),
    ("VERIFY_TIME", "23:59", True, "23:59"),
    ("VERIFY_DAY", "sun", True, "sun"),
    ("VERIFY_DAY", "sunday", False, None),
    ("VERIFY_MODE", "replace", True, "replace"),
    ("SYSLOG_PROTOCOL", "tls", False, None),
    ("REQUIRE_REFRESH_DONE", True, True, "true"),
    ("REQUIRE_REFRESH_DONE", "off", True, "false"),
    ("SOURCE_ROOT", "/home/pgbackups/", True, "/home/pgbackups"),
    ("SOURCE_ROOT", "relative/path", False, None),
    ("SOURCE_ROOT", "/bad\npath", False, None),
    ("KUMA_PUSH_URL", "", True, ""),
    ("KUMA_PUSH_URL", "http://kuma:3001/api/push/abc?status=up&msg=OK&ping=", True,
     "http://kuma:3001/api/push/abc?status=up&msg=OK&ping="),
    ("KUMA_PUSH_URL", "ftp://kuma/push", False, None),
    ("KUMA_PUSH_URL", "javascript:alert(1)", False, None),
    ("SYSLOG_TAG", "321backup", True, "321backup"),
    ("SYSLOG_TAG", "bad tag", False, None),
    ("NO_SUCH_KEY", "x", False, None),
])
def test_validate(key, raw, ok, cleaned):
    got_ok, got_clean, msg = validate(key, raw)
    assert got_ok is ok, msg
    if ok:
        assert got_clean == cleaned
    else:
        assert msg


def test_schema_defaults_are_valid():
    for key, s in SCHEMA_MAP.items():
        ok, _clean, msg = validate(key, s["default"])
        assert ok, f"{key}: default {s['default']!r} invalid: {msg}"


def test_update_setting_persists_and_coerces(app):
    from app import db
    from app.models import AppSetting
    update_setting(app, "RESERVE_PERCENT", "25", apply=False)
    assert app.config["RESERVE_PERCENT"] == 25
    assert db.session.get(AppSetting, "RESERVE_PERCENT").value == "25"
    update_setting(app, "FULL_READ_VERIFY", "no", apply=False)
    assert app.config["FULL_READ_VERIFY"] is False
    with pytest.raises(ValueError):
        update_setting(app, "RESERVE_PERCENT", "99")
    assert app.config["RESERVE_PERCENT"] == 25


# ── syslog frames ────────────────────────────────────────────────────────

NOW = datetime(2026, 12, 1, 3, 30, 5, 123000, tzinfo=timezone.utc)


def test_build_frame_rfc5424():
    raw = build_frame("rfc5424", 16, logging.WARNING, "321backup", "NIGHT_COPIED a\nb",
                      hostname="headset.example", now=NOW, pid=42).decode()
    # local0 (16) * 8 + warning (4) = 132
    m = re.match(r"^<132>1 (\S+) headset 321backup 42 - - ﻿NIGHT_COPIED a b$", raw)
    assert m, raw
    ts = datetime.fromisoformat(m.group(1))
    assert ts.tzinfo is not None and ts == NOW
    assert m.group(1).count(".") == 1 and len(m.group(1).split(".")[1][:3]) == 3


def test_build_frame_rfc3164():
    now = datetime(2026, 3, 5, 4, 7, 9).astimezone()
    raw = build_frame("rfc3164", 23, logging.ERROR, "321backup", "boom", hostname="headset", now=now,
                      pid=7).decode()
    # local7 (23) * 8 + err (3) = 187; day padded to width 2
    assert raw == f"<187>Mar  5 {now:%H:%M:%S} headset 321backup[7]: boom"


def test_build_frame_info_and_daemon():
    raw = build_frame("rfc3164", 3, logging.INFO, "t", "x", hostname="h", now=NOW, pid=1)
    assert raw.startswith(b"<30>")


def _udp_server():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    s.settimeout(5)
    return s


@pytest.mark.parametrize("fmt", ["rfc5424", "rfc3164"])
def test_syslog_udp_round_trip(app, fmt):
    srv = _udp_server()
    try:
        apply_settings(app, {"SYSLOG_ENABLED": "true", "SYSLOG_HOST": "127.0.0.1",
                             "SYSLOG_PORT": str(srv.getsockname()[1]), "SYSLOG_PROTOCOL": "udp",
                             "SYSLOG_FORMAT": fmt, "SYSLOG_FACILITY": "local3", "SYSLOG_TAG": "321b-test"})
        apply_syslog_config(app)
        events.event("WARNING", "DRIVE_REMOVED", "Blue-1 removed while a job was using it", drive="Blue-1")
        data = srv.recv(8192).decode()
        assert data.startswith(f"<{19 * 8 + 4}>")
        assert "321b-test" in data
        assert "DRIVE_REMOVED drive=Blue-1 Blue-1 removed while a job was using it" in data
        if fmt == "rfc5424":
            assert data.startswith("<156>1 ")
        res = send_test_message(app, "hello from tests")
        assert res["sent"] is True
        assert "SYSLOG_TEST hello from tests" in srv.recv(8192).decode()
    finally:
        srv.close()
        apply_settings(app, {"SYSLOG_ENABLED": "false"})
        apply_syslog_config(app)


def test_syslog_tcp_round_trip(app):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(5)
    got = []

    def accept():
        conn, _ = srv.accept()
        conn.settimeout(5)
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
        got.append(buf)
        conn.close()

    t = threading.Thread(target=accept)
    t.start()
    try:
        apply_settings(app, {"SYSLOG_ENABLED": "true", "SYSLOG_HOST": "127.0.0.1",
                             "SYSLOG_PORT": str(srv.getsockname()[1]), "SYSLOG_PROTOCOL": "tcp",
                             "SYSLOG_FORMAT": "rfc5424"})
        apply_syslog_config(app)
        assert send_test_message(app, "tcp test")["sent"] is True
        t.join(5)
        assert got and got[0].endswith(b"\n") and b"SYSLOG_TEST tcp test" in got[0]
    finally:
        srv.close()
        apply_settings(app, {"SYSLOG_ENABLED": "false"})
        apply_syslog_config(app)


def test_syslog_disabled(app):
    apply_syslog_config(app)
    assert send_test_message(app)["sent"] is False


# ── events ───────────────────────────────────────────────────────────────

def test_format_event():
    assert events.format_event("NIGHT_COPIED", "copied", drive="Blue-1", night="2026-12-01") == \
        "NIGHT_COPIED drive=Blue-1 night=2026-12-01 copied"
    assert events.format_event("X", "", a="two words", b=None, c='q"t', d="") == 'X a="two words" c="q\\"t" d=""'
    assert events.format_event("JOB_DONE", "msg", job=3) == "JOB_DONE job=3 msg"


def test_event_persists_and_trims(app):
    from app.models import Event
    for i in range(12):
        events.event("INFO", "TEST_EVENT", f"n{i}", i=i)
    events.event("ERROR", "TEST_ERR", "bad", persist=False)
    rows = Event.query.order_by(Event.id).all()
    assert [r.code for r in rows].count("TEST_EVENT") == 12
    assert not any(r.code == "TEST_ERR" for r in rows)
    assert rows[-1].message == "TEST_EVENT i=11 n11"
    events.trim_events(keep=5)
    left = Event.query.order_by(Event.id).all()
    assert len(left) == 5 and left[-1].message.endswith("n11")


def test_event_never_raises(app, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("database is gone")
    monkeypatch.setattr("sqlalchemy.orm.Session", boom)
    events.event("INFO", "STILL_FINE", "x")
