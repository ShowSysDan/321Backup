"""
Syslog output for 321Backup.

Everything 321Backup reports (job steps, drive events, verify results) is
logged on the "321backup" logger tree. apply_syslog_config() (re)attaches one
handler to that logger based on the SYSLOG_* settings:

  * SYSLOG_ENABLED false     → no handler
  * SYSLOG_HOST empty        → local /dev/log (journald/rsyslog on headset)
  * SYSLOG_HOST set          → remote, UDP or TCP, RFC 5424 or RFC 3164 framing

The remote handler builds complete syslog frames itself (PRI, timestamp,
hostname, tag) because Python's SysLogHandler sends neither a timestamp nor a
hostname, which most syslog servers then fill in badly. Frames go through a
bounded queue to one sender thread, so a dead or silent syslog server never
slows down or blocks the caller; failures are counted and shown as a (non-DOWN)
alert, never raised.
"""
import logging
import logging.handlers
import os
import queue
import socket
import threading
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

APP_LOGGER = "321backup"

_FACILITIES = {
    "user": 1, "daemon": 3,
    "local0": 16, "local1": 17, "local2": 18, "local3": 19,
    "local4": 20, "local5": 21, "local6": 22, "local7": 23,
}
_SEVERITY = {
    logging.CRITICAL: 2, logging.ERROR: 3, logging.WARNING: 4,
    logging.INFO: 6, logging.DEBUG: 7,
}
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _severity(levelno: int) -> int:
    for lvl in (logging.CRITICAL, logging.ERROR, logging.WARNING, logging.INFO):
        if levelno >= lvl:
            return _SEVERITY[lvl]
    return 7


def build_frame(fmt: str, facility: int, levelno: int, tag: str, msg: str,
                hostname: str | None = None, now: datetime | None = None, pid: int | None = None) -> bytes:
    """Return one syslog message (no transport framing). Pure; unit-tested."""
    pri = facility * 8 + _severity(levelno)
    host = (hostname or socket.gethostname() or "-").split(".")[0] or "-"
    pid = pid if pid is not None else os.getpid()
    msg = msg.replace("\n", " ").replace("\r", " ")
    if fmt == "rfc3164":
        t = (now or datetime.now()).astimezone()
        ts = f"{_MONTHS[t.month - 1]} {t.day:>2} {t:%H:%M:%S}"
        return f"<{pri}>{ts} {host} {tag}[{pid}]: {msg}".encode("utf-8", "replace")
    t = (now or datetime.now(timezone.utc)).astimezone()
    ts = t.isoformat(timespec="milliseconds")
    # RFC 5424: <PRI>1 TIMESTAMP HOSTNAME APP-NAME PROCID MSGID SD MSG
    return f"<{pri}>1 {ts} {host} {tag} {pid} - - ﻿{msg}".encode("utf-8", "replace")


QUEUE_MAX = 2000                # frames waiting for the sender; more are dropped (and counted)
CONNECT_TIMEOUT = 3
BACKOFF_MAX = 60                # seconds between reconnect attempts while the server is down
PROBLEM_AFTER = 60              # report "syslog unreachable" after this many seconds of failures

_current: "RemoteSyslogHandler | None" = None


class RemoteSyslogHandler(logging.Handler):
    """Sends frames from ONE background thread through a bounded queue.

    emit() never touches the network: it only queues the frame (dropping it when the
    queue is full). A syslog server that does not answer therefore never slows a job,
    a page or a dock poll, and never holds a caller's lock (OPS-2). The sender
    reconnects with a growing pause, resolves the host again after a failure, and
    records since when sending fails (problem())."""

    def __init__(self, host: str, port: int, protocol: str, facility: int, tag: str, fmt: str):
        super().__init__()
        self.host, self.port, self.protocol = host, port, protocol
        self.facility, self.tag, self.fmt = facility, tag, fmt
        self._sock = None
        self._addr = None
        self._closed = False
        self._lock_io = threading.Lock()
        self._queue: "queue.Queue[bytes | None]" = queue.Queue(maxsize=QUEUE_MAX)
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self.dropped = 0
        self.failing_since: float | None = None
        self.last_error = ""

    # ── network (sender thread, or the Test button) ──
    def _resolve(self):
        infos = socket.getaddrinfo(self.host, self.port, 0,
                                   socket.SOCK_STREAM if self.protocol == "tcp" else socket.SOCK_DGRAM)
        return infos[0][0], infos[0][4]

    def _connect(self):
        if self._addr is None:
            self._addr = self._resolve()
        family, addr = self._addr
        if self.protocol == "tcp":
            s = socket.socket(family, socket.SOCK_STREAM)
            try:
                s.settimeout(CONNECT_TIMEOUT)
                s.connect(addr)
            except BaseException:
                s.close()
                raise
        else:
            s = socket.socket(family, socket.SOCK_DGRAM)
            s.settimeout(CONNECT_TIMEOUT)
        return s

    def _send(self, sock, data: bytes) -> None:
        if self.protocol == "tcp":
            sock.sendall(data + b"\n")  # RFC 6587 non-transparent framing
        else:
            sock.sendto(data, self._addr[1])

    def _drop_sock(self) -> None:
        try:
            if self._sock:
                self._sock.close()
        except OSError:
            pass
        self._sock = None
        self._addr = None             # resolve again next time (DNS may have changed)

    def send_raw(self, data: bytes) -> None:
        """Send one frame now (sender thread, or the settings Test button). Raises OSError."""
        with self._lock_io:
            if self._closed:
                # A line logged while a settings change replaced this handler: send it on a
                # socket of its own and close it, so nothing stays open on a closed handler.
                with self._connect() as sock:
                    self._send(sock, data)
                self._addr = None
                return
            for attempt in (1, 2):
                try:
                    if self._sock is None:
                        self._sock = self._connect()
                    self._send(self._sock, data)
                    return
                except OSError:
                    self._drop_sock()
                    if attempt == 2:
                        raise

    def _run(self) -> None:
        backoff = 0.0
        while True:
            data = self._queue.get()
            if data is None:
                return
            if backoff:
                time.sleep(backoff)
            try:
                self.send_raw(data)
                backoff = 0.0
                self.failing_since = None
            except OSError as exc:
                self.dropped += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                if self.failing_since is None:
                    self.failing_since = time.time()
                backoff = min(BACKOFF_MAX, max(1.0, backoff * 2))

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True, name="syslog-sender")
                self._thread.start()

    def emit(self, record):
        try:
            frame = build_frame(self.fmt, self.facility, record.levelno, self.tag, self.format(record))
            if self._closed:
                self.send_raw(frame)
                return
            self._ensure_thread()
            try:
                self._queue.put_nowait(frame)
            except queue.Full:
                self.dropped += 1
        except Exception:
            self.dropped += 1          # never print tracebacks for a syslog problem

    def handleError(self, record):    # counted in emit(); nothing on stderr
        self.dropped += 1

    def problem(self) -> str | None:
        since = self.failing_since
        if since is None or time.time() - since < PROBLEM_AFTER:
            return None
        when = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return (f"cannot send to the syslog server {self.host}:{self.port}/{self.protocol} since {when} "
                f"({self.last_error}); {self.dropped} line(s) dropped. The event feed and job logs in 321Backup "
                "are complete")

    def close(self, flush_seconds: float = 2.0):
        t = self._thread
        if t is not None and t.is_alive():
            try:
                self._queue.put(None, timeout=flush_seconds)
            except queue.Full:
                # The server is down and the backlog is full: without room for the sentinel
                # the sender would work through it for hours and then block on get() forever,
                # one leaked thread per settings save. Those frames cannot go out anyway.
                try:
                    while True:
                        self._queue.get_nowait()
                        self.dropped += 1
                except queue.Empty:
                    pass
                try:
                    self._queue.put_nowait(None)
                except queue.Full:
                    pass
            t.join(flush_seconds)      # lines already queued go out first
        with self._lock_io:
            self._closed = True
            self._drop_sock()
        super().close()


def problem() -> str | None:
    """'syslog unreachable since …' while the remote syslog server cannot be reached."""
    h = _current
    return h.problem() if h is not None and not h._closed else None


def _remove_existing(target: logging.Logger) -> None:
    for h in list(target.handlers):
        if getattr(h, "_321backup_syslog", False):
            try:
                h.close()
            except Exception:
                pass
            target.removeHandler(h)


def apply_syslog_config(app):
    global _current
    _current = None
    # A failing handler must never print a traceback per line to stderr/journald.
    logging.raiseExceptions = False
    cfg = app.config
    app_log = logging.getLogger(APP_LOGGER)
    app_log.setLevel(logging.INFO)
    _remove_existing(app_log)
    if not cfg.get("SYSLOG_ENABLED", True):
        return None

    facility = _FACILITIES.get(str(cfg.get("SYSLOG_FACILITY", "local0")).lower(), 16)
    tag = cfg.get("SYSLOG_TAG") or "321backup"
    fmt = cfg.get("SYSLOG_FORMAT") or "rfc5424"
    host = (cfg.get("SYSLOG_HOST") or "").strip()
    formatter = logging.Formatter("%(message)s")

    if host:
        handler = RemoteSyslogHandler(host, int(cfg.get("SYSLOG_PORT") or 514),
                                      cfg.get("SYSLOG_PROTOCOL") or "udp", facility, tag, fmt)
        target = f"{host}:{cfg.get('SYSLOG_PORT') or 514}/{cfg.get('SYSLOG_PROTOCOL') or 'udp'}"
    else:
        handler = None
        for addr in ("/dev/log", "/var/run/syslog"):
            try:
                handler = logging.handlers.SysLogHandler(address=addr, facility=facility)
                handler.ident = f"{tag}: "
                break
            except OSError:
                continue
        if handler is None:
            logger.warning("syslog: no local socket and no remote host configured")
            return None
        target = "local socket"
    handler.setFormatter(formatter)
    handler.setLevel(logging.INFO)
    handler._321backup_syslog = True
    app_log.addHandler(handler)
    if isinstance(handler, RemoteSyslogHandler):
        _current = handler
    logger.info("syslog: → %s (facility=%s, format=%s, tag=%s)", target,
                cfg.get("SYSLOG_FACILITY"), fmt, tag)
    return handler


def send_test_message(app, message: str = "321Backup syslog test") -> dict:
    app_log = logging.getLogger(APP_LOGGER)
    handlers = [h for h in app_log.handlers if getattr(h, "_321backup_syslog", False)]
    if not handlers:
        return {"sent": False, "reason": "Syslog is disabled or no target could be opened."}
    h = handlers[0]
    try:
        if isinstance(h, RemoteSyslogHandler):
            h.send_raw(build_frame(h.fmt, h.facility, logging.INFO, h.tag, f"SYSLOG_TEST {message}"))
            target = f"{h.host}:{h.port}/{h.protocol}"
        else:
            app_log.info("SYSLOG_TEST %s", message)
            target = "local socket"
    except OSError as exc:
        return {"sent": False, "reason": f"Send failed: {exc}"}
    return {"sent": True, "target": target, "format": app.config.get("SYSLOG_FORMAT"),
            "message": message}
