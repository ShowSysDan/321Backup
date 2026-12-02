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
hostname, which most syslog servers then fill in badly. Failures to send never
raise into the caller: a dead syslog server must not stop a backup.
"""
import logging
import logging.handlers
import os
import socket
import threading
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


class RemoteSyslogHandler(logging.Handler):
    def __init__(self, host: str, port: int, protocol: str, facility: int, tag: str, fmt: str):
        super().__init__()
        self.host, self.port, self.protocol = host, port, protocol
        self.facility, self.tag, self.fmt = facility, tag, fmt
        self._sock = None
        self._lock_io = threading.Lock()

    def _connect(self):
        if self.protocol == "tcp":
            s = socket.create_connection((self.host, self.port), timeout=3)
        else:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(3)
        return s

    def send_raw(self, data: bytes) -> None:
        with self._lock_io:
            for attempt in (1, 2):
                try:
                    if self._sock is None:
                        self._sock = self._connect()
                    if self.protocol == "tcp":
                        self._sock.sendall(data + b"\n")  # RFC 6587 non-transparent framing
                    else:
                        self._sock.sendto(data, (self.host, self.port))
                    return
                except OSError:
                    try:
                        if self._sock:
                            self._sock.close()
                    except OSError:
                        pass
                    self._sock = None
                    if attempt == 2:
                        raise

    def emit(self, record):
        try:
            frame = build_frame(self.fmt, self.facility, record.levelno, self.tag, self.format(record))
            self.send_raw(frame)
        except Exception:
            self.handleError(record)

    def close(self):
        with self._lock_io:
            if self._sock:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
        super().close()


def _remove_existing(target: logging.Logger) -> None:
    for h in list(target.handlers):
        if getattr(h, "_321backup_syslog", False):
            try:
                h.close()
            except Exception:
                pass
            target.removeHandler(h)


def apply_syslog_config(app):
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
