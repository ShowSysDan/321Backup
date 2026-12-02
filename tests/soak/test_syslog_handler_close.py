"""Leak found by the soak test: a log line emitted while a settings change replaced the
syslog handler reconnected the closed handler, and that socket was never closed
(ResourceWarning: unclosed socket). Fast; runs in the normal suite."""
import logging
import socket
import threading

import pytest

from app.services.syslog_service import RemoteSyslogHandler


@pytest.fixture
def tcp_sink():
    srv = socket.create_server(("127.0.0.1", 0))
    srv.settimeout(5)
    got: list[bytes] = []
    conns: list[int] = []

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            conns.append(1)
            with c:
                while True:
                    data = c.recv(65536)
                    if not data:
                        break
                    got.append(data)

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    yield srv.getsockname()[1], got, conns
    srv.close()


@pytest.mark.parametrize("protocol", ["tcp", "udp"])
def test_emit_after_close_keeps_no_socket_open(protocol, tcp_sink):
    port, got, _ = tcp_sink
    udp = None
    if protocol == "udp":
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("127.0.0.1", 0))
        udp.settimeout(5)
        port = udp.getsockname()[1]
    h = RemoteSyslogHandler("127.0.0.1", port, protocol, 16, "321backup", "rfc5424")
    try:
        h.emit(logging.makeLogRecord({"msg": "before close", "levelno": logging.INFO}))
        h.close()
        h.emit(logging.makeLogRecord({"msg": "after close", "levelno": logging.INFO}))
        assert h._sock is None                      # nothing left open on the replaced handler
        if udp is not None:
            msgs = [udp.recv(65536), udp.recv(65536)]
        else:
            import time
            for _ in range(50):
                if b"after close" in b"".join(got):
                    break
                time.sleep(0.05)
            msgs = [b"".join(got)]
        assert any(b"after close" in m for m in msgs)  # the racing line is still delivered
    finally:
        h.close()
        if udp is not None:
            udp.close()
