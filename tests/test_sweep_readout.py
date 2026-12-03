"""Sweep fixes: a permanently taken SSH port is reported once (not every watchdog
restart), and replacing a remote syslog handler whose backlog is full stops its sender."""
from __future__ import annotations

import socket
import threading

from app.models import Event
from app.services import syslog_service, terminal


def test_taken_port_is_persisted_once_across_watchdog_restarts(app, monkeypatch):
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    monkeypatch.setitem(app.config, "TERMINAL_SSH_PORT", port)
    monkeypatch.setitem(app.config, "TERMINAL_HOST_KEY", str(app.config["SIM_DRIVE_ROOT"]) + "-hostkey")
    monkeypatch.setenv("TERMINAL_BIND", "127.0.0.1")
    monkeypatch.setitem(app.config, "TERMINAL_BIND", "127.0.0.1")
    monkeypatch.setattr(terminal, "LISTEN_RETRY_SECONDS", 0)
    monkeypatch.setattr(terminal, "RESTART_SECONDS", 0)
    try:
        srv = terminal.start(app)
        srv.thread.join(10)
        for _ in range(3):
            terminal.check(app)
            terminal.server().thread.join(10)
        assert Event.query.filter_by(code="TERMINAL_LISTEN_FAILED").count() == 1
        assert "cannot listen" in terminal.problem()

        monkeypatch.setattr(terminal, "REPORT_AGAIN_SECONDS", 0)     # a day later
        terminal.check(app)
        terminal.server().thread.join(10)
        assert Event.query.filter_by(code="TERMINAL_LISTEN_FAILED").count() == 2

        monkeypatch.setattr(terminal, "REPORT_AGAIN_SECONDS", 86400)
        blocker.close()
        terminal.check(app)
        assert terminal.server().running
        assert terminal._reported is None, "a later failure is reported again"
    finally:
        blocker.close()
        terminal.stop()


def test_close_with_a_full_backlog_stops_the_sender(monkeypatch):
    monkeypatch.setattr(syslog_service, "QUEUE_MAX", 5)
    h = syslog_service.RemoteSyslogHandler("127.0.0.1", 9, "tcp", 16, "t", "rfc5424")
    gate, entered = threading.Event(), threading.Event()

    def stuck(data):                  # the server is down: every send hangs, then fails
        entered.set()
        gate.wait(10)
        raise OSError("down")
    monkeypatch.setattr(h, "send_raw", stuck)
    h._ensure_thread()
    h._queue.put_nowait(b"first")
    assert entered.wait(5)
    for _ in range(5):
        h._queue.put_nowait(b"x")
    assert h._queue.full()
    h.close(flush_seconds=0.2)
    gate.set()
    h._thread.join(5)
    assert not h._thread.is_alive()
    assert h._queue.empty()
