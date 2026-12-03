"""
Status readout over SSH: a read-only, full-screen status board in any terminal.

    ssh -p 5322 status@headset

An SSH server (asyncssh) is embedded in the app, modelled on FetchLog's terminal live
view. There is no login: any user name, no password, no key, the same as the web UI.
What makes that acceptable is that the readout can only be looked at:

* Only an interactive shell with a terminal (PTY) gets the live view. A command
  (``ssh host -p 5322 anything``) or a session without a terminal (``ssh -T``) gets a
  one-shot plain-text snapshot and the session ends; nothing is ever run.
* Subsystems (sftp), scp, port forwarding (local and remote), agent and X11 forwarding
  are refused.
* The only keys are q (quit), p (pause), w (wrap long log lines) and Ctrl-C/Ctrl-D.
  Everything else typed is ignored, and a client that floods input is disconnected.
* Every string from data goes through terminal_view.clean(), so drive names, event
  messages and alerts cannot send escape sequences to a viewer's terminal.

Threading: the app is Flask under gunicorn (gthread, one worker), not asyncio. The
server runs in ONE daemon thread with its own event loop (started from create_app with
the scheduler, stopped at exit). One task in that loop builds a snapshot every
TERMINAL_REFRESH_SECONDS (only while someone is watching) in a one-thread executor with
an app context, so SQLite never blocks the loop; every session renders from that shared
snapshot and sends only the lines that changed.

Settings (.env only, shown read-only on /settings): TERMINAL_SSH_PORT (5322, 0 = off),
TERMINAL_BIND (0.0.0.0), TERMINAL_MAX_SESSIONS (8). Editable: TERMINAL_REFRESH_SECONDS
(2), TERMINAL_ASCII (off). The host key is created once at data/ssh_host_key (ed25519,
0600) and reused, so clients do not see a changed-key warning after a restart.
"""
from __future__ import annotations

import asyncio
import atexit
import errno
import logging
import os
import re
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor

from app.services import terminal_view as view

logger = logging.getLogger(__name__)

ENTER = "\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[H\x1b[2J"     # alt screen, hide cursor, no autowrap
LEAVE = "\x1b[0m\x1b[?7h\x1b[?25h\x1b[2J\x1b[H\x1b[?1049l"
INPUT_BYTES_PER_SECOND = 1024        # more than this (sustained 2 s) = a flood: disconnect
REQUEST_COST_BYTES = 8               # a window-change/signal/break request counts as this much input
SLOW_CLIENT_BYTES = 1 << 20          # unsent output (channel + socket) above this = a dead/slow client: drop it
RESIZE_DELAY = 0.1                   # resizes are coalesced: one redraw per this many seconds at most
CONNECT_EVENT_SECONDS = 60           # persist TERMINAL_CONNECT/DISCONNECT at most this often per client
NO_SESSION_SECONDS = 60              # a connection with no open session is closed after this
KEEPALIVE_SECONDS = 30               # keepalives find dead clients (no idle timeout otherwise)
KEEPALIVE_MISSES = 3
LOGIN_TIMEOUT = 10
PER_IP_CONNECTIONS = 4               # connections from one address at the same time
CHANNELS_PER_CONNECTION = 2          # sessions (channels) on one connection at the same time
PAUSE_SECONDS = 60                   # a paused log panel resumes by itself after this
LISTEN_RETRY_SECONDS = 120           # port in use at start (a gunicorn reload): keep trying this long
RESTART_SECONDS = 300                # the watchdog restarts a readout that is off at most this often
REPORT_AGAIN_SECONDS = 86400         # the same start failure is persisted as an event at most this often
LOG_EVERY_SECONDS = 60               # per-client warnings are logged at most this often
ACCEPT_ENV = ("LANG", "LC_ALL", "LC_CTYPE")
ASCII_TERMS = frozenset({"dumb", "vt52", "vt100", "vt102", "vt220", "unknown"})
_TERM_RE = re.compile(r"^[A-Za-z0-9._+-]{1,32}$")


def _import_asyncssh():
    with warnings.catch_warnings():
        # cryptography warns about DSA support at import time; 321Backup never uses DSA.
        warnings.simplefilter("ignore")
        import asyncssh
    return asyncssh


def wants_ascii(term: str | None, env: dict | None, username: str | None = None, forced: bool = False) -> bool:
    """Plain ASCII drawing for dumb/vt100 terminals, a non-UTF-8 locale sent by the
    client (LANG/LC_ALL/LC_CTYPE), the user name "ascii", or TERMINAL_ASCII."""
    if forced or (username or "").lower() == "ascii":
        return True
    if (term or "").lower() in ASCII_TERMS:
        return True
    env = env or {}
    for k in ("LC_ALL", "LC_CTYPE", "LANG"):
        v = env.get(k)
        if v:
            v = str(v).lower().replace("-", "")
            return "utf8" not in v
    return False


def safe_term(term) -> str:
    """The client's terminal type if it looks like one (xterm-256color), else '?'. It is
    shown in an event, so free text from the client never gets there."""
    t = str(term or "")
    return t if _TERM_RE.match(t) else "?"


_log_times: dict = {}


def log_limited(level: int, key, msg: str, *args) -> None:
    """Log at most once per LOG_EVERY_SECONDS per key (client warnings, refusals): a client
    on the network cannot flood the journal with them."""
    now = time.monotonic()
    if now - _log_times.get(key, -1e9) < LOG_EVERY_SECONDS:
        return
    if len(_log_times) > 1000:
        _log_times.clear()
    _log_times[key] = now
    logger.log(level, msg, *args)


def load_or_create_host_key(asyncssh, path: str):
    """The persistent host key: read it, or create it once (ed25519, mode 0600)."""
    if os.path.exists(path):
        st = os.stat(path)
        if st.st_mode & 0o077:
            os.chmod(path, 0o600)
            logger.warning("status readout: %s was readable by others; set to 0600", path)
        return asyncssh.read_private_key(path)
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, mode=0o700, exist_ok=True)
    key = asyncssh.generate_private_key("ssh-ed25519", comment="321backup-status")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key.export_private_key())
    logger.info("status readout: created SSH host key %s", path)
    return key


def _int_cfg(app, key: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(app.config.get(key, default))
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


class StatusServer:
    """The SSH server, its event-loop thread, the shared snapshot and the sessions."""

    def __init__(self, app, *, bind: str, port: int, host_key_path: str, max_sessions: int = 8,
                 listen_retry_seconds: float = 0, per_ip: int = PER_IP_CONNECTIONS):
        self.app = app
        self.listen_retry_seconds = max(0.0, float(listen_retry_seconds))
        self.per_ip = max(1, int(per_ip))
        self.retrying = False           # the port was in use; trying again (listen_retry_seconds)
        self._repeat = False            # this start failed the same way as one already reported
        self.was_running = False
        self.stopping = False
        self._retry_task = None
        self.bind = bind
        self.want_port = int(port)
        self.host_key_path = host_key_path
        self.max_sessions = max(1, int(max_sessions))
        self.max_connections = self.max_sessions * 2 + 4
        self.port: int | None = None
        self.error: str | None = None
        self.fingerprint: str | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.sessions: set = set()
        self.conns: set = set()
        self.conn_peer: dict = {}
        self.snapshot: dict | None = None
        self.snapshot_at = 0.0
        self._acceptor = None
        self._executor: ThreadPoolExecutor | None = None
        self._ready = threading.Event()
        self._wake: asyncio.Event | None = None
        self._build_lock: asyncio.Lock | None = None
        self._refresh_task = None
        self._last_event: dict = {}
        self._tasks: set = set()

    # ── lifecycle (called from other threads) ────────────────────────────
    def start(self, timeout: float = 20.0) -> bool:
        self.thread = threading.Thread(target=self._run, name="321b-ssh-status", daemon=True)
        self.thread.start()
        self._ready.wait(timeout)
        return self.port is not None

    def stop(self, timeout: float = 10.0) -> None:
        self.stopping = True
        loop, thread = self.loop, self.thread
        if loop is not None and thread is not None and thread.is_alive():
            try:
                loop.call_soon_threadsafe(self._stop_in_loop)
            except RuntimeError:
                pass
            thread.join(timeout)

    def _stop_in_loop(self) -> None:
        if self._retry_task is not None and not self._retry_task.done():
            self._retry_task.cancel()
        else:
            self.loop.stop()

    @property
    def running(self) -> bool:
        return self.port is not None and self.thread is not None and self.thread.is_alive()

    # ── the loop thread ─────────────────────────────────────────────────
    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self.loop = loop
        asyncio.set_event_loop(loop)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="321b-ssh-snap")
        try:
            ok = loop.run_until_complete(self._listen())
            if not ok and self.retrying and not self.stopping:
                self._ready.set()                   # start() returns; keep trying in the background
                self._retry_task = loop.create_task(self._retry_listen())
                try:
                    ok = loop.run_until_complete(self._retry_task)
                except asyncio.CancelledError:
                    ok = False
                self.retrying = False
            self._ready.set()
            if ok and not self.stopping:
                loop.run_forever()
            if ok:
                loop.run_until_complete(self._close_all())
        except BaseException as exc:            # SystemExit/KeyboardInterrupt in a callback too
            logger.exception("status readout: server thread failed")
            if not self.stopping:
                self.error = f"the server thread stopped: {type(exc).__name__}: {exc}"
                self._event_sync("ERROR", "TERMINAL_STOPPED",
                                 "status readout over SSH stopped unexpectedly "
                                 f"({type(exc).__name__}: {exc}); the watchdog restarts it", True)
            try:
                loop.run_until_complete(self._close_all())
            except BaseException:
                logger.debug("status readout: close after failure", exc_info=True)
        finally:
            self.retrying = False
            self._ready.set()
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.run_until_complete(loop.shutdown_default_executor())
            except Exception:
                logger.debug("status readout: loop cleanup", exc_info=True)
            loop.close()
            asyncio.set_event_loop(None)
            self._executor.shutdown(wait=True)
            self.port = None

    def _fail(self, message: str, retry: bool = False, quiet: bool = False) -> bool:
        global _reported
        self.error = message
        if quiet:                       # a retry: reported once already
            return False
        # Each watchdog restart is a new StatusServer: without this, a port that stays taken
        # would persist an ERROR event every RESTART_SECONDS and push real events out of the
        # trimmed event table. The alert banner (problem()) shows the ongoing condition.
        now = time.monotonic()
        if (_reported is not None and _reported[0] == message
                and now - _reported[1] < REPORT_AGAIN_SECONDS):
            self._repeat = True
            logger.info("status readout over SSH is still off: %s", message)
            return False
        _reported = (message, now)
        if retry:
            message += f"; trying again for {int(self.listen_retry_seconds)} s"
        logger.error("status readout over SSH is OFF: %s (the rest of 321Backup keeps running)", message)
        self._event_sync("ERROR", "TERMINAL_LISTEN_FAILED",
                         f"status readout over SSH is off: {message}", True)
        return False

    async def _retry_listen(self) -> bool:
        """The port was in use (typically: a gunicorn reload starts the new worker while
        the old one still holds it). Try again with a growing pause."""
        end = time.monotonic() + self.listen_retry_seconds
        pause = 1.0
        while time.monotonic() < end:
            await asyncio.sleep(min(pause, max(0.1, end - time.monotonic())))
            pause = min(pause * 2, 15.0)
            if await self._listen(quiet=True):
                logger.info("status readout over SSH: the port is free again; listening")
                self._event_sync("INFO", "TERMINAL_LISTENING",
                                 f"status readout over SSH is listening again on port {self.port}", True)
                return True
        logger.log(logging.INFO if self._repeat else logging.ERROR,
                   "status readout over SSH is OFF: %s (gave up after %d s)", self.error,
                   int(self.listen_retry_seconds))
        return False

    async def _listen(self, quiet: bool = False) -> bool:
        try:
            asyncssh = _import_asyncssh()
        except ImportError:
            return self._fail("the asyncssh package is not installed (pip install -r requirements.txt)",
                              quiet=quiet)
        try:
            key = load_or_create_host_key(asyncssh, self.host_key_path)
        except Exception as exc:
            return self._fail(f"cannot read or create the host key {self.host_key_path}: {exc}", quiet=quiet)
        try:
            self.fingerprint = key.get_fingerprint("sha256")
        except Exception:
            self.fingerprint = None
        server_cls, session_cls, busy_cls = _make_classes(asyncssh, self)
        self._wake = self._wake or asyncio.Event()
        self._build_lock = self._build_lock or asyncio.Lock()
        # asyncssh logs every connection and every window change at INFO: a client on the
        # network could flood the journal (and push real events out of journald's rate
        # limit). Only its warnings and errors are kept.
        logging.getLogger("asyncssh").setLevel(logging.WARNING)
        try:
            self._acceptor = await asyncssh.listen(
                self.bind or None, self.want_port,
                server_factory=server_cls,
                server_host_keys=[key],
                encoding="utf-8",
                line_editor=False,
                allow_scp=False,
                sftp_factory=None,
                agent_forwarding=False,
                x11_forwarding=False,
                keepalive_interval=KEEPALIVE_SECONDS,
                keepalive_count_max=KEEPALIVE_MISSES,
                login_timeout=LOGIN_TIMEOUT,
                accept_env=list(ACCEPT_ENV),
            )
        except OSError as exc:
            in_use = exc.errno == errno.EADDRINUSE
            msg = (f"cannot listen on {self.bind or '*'}:{self.want_port}: "
                   f"{exc.strerror or exc} (is another program using that port? "
                   "Change TERMINAL_SSH_PORT in .env, or 0 to turn it off)")
            retry = in_use and self.listen_retry_seconds > 0 and not quiet
            if quiet:
                self.error = msg
                return False
            self.retrying = retry
            return self._fail(msg, retry=retry)
        self._session_cls, self._busy_cls = session_cls, busy_cls
        self.port = self._acceptor.get_port()
        self.error = None
        _clear_reported()               # a later failure is news again
        self.was_running = True
        self._start_refresh()
        logger.info("status readout over SSH on %s:%d (no password, read-only) - connect with: "
                    "ssh -p %d status@<this host>%s", self.bind or "*", self.port, self.port,
                    f"; host key {self.fingerprint}" if self.fingerprint else "")
        return True

    async def _close_all(self) -> None:
        """Goodbye line to every viewer, then close the listener and every connection and
        wait for all of them together (at most 3 s), so a stalled client never delays
        the shutdown of the app."""
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        for s in list(self.sessions):
            s.close("321Backup is stopping. Reconnect in a moment.")
        waits = []
        if self._acceptor is not None:
            self._acceptor.close()
            waits.append(self._acceptor.wait_closed())
        for conn in list(self.conns):
            conn.close()
            waits.append(conn.wait_closed())
        if waits:
            try:
                await asyncio.wait_for(asyncio.gather(*waits, return_exceptions=True), 3)
            except (asyncio.TimeoutError, Exception):
                for conn in list(self.conns):
                    try:
                        conn.abort()
                    except Exception:
                        pass

    # ── snapshot ─────────────────────────────────────────────────────────
    def refresh_seconds(self) -> int:
        return _int_cfg(self.app, "TERMINAL_REFRESH_SECONDS", 2, 1, 60)

    def log_mode(self) -> str:
        mode = str(self.app.config.get("TERMINAL_LOG") or "small").strip().lower()
        return mode if mode in view.LOG_MODES else "small"

    def force_ascii(self) -> bool:
        return bool(self.app.config.get("TERMINAL_ASCII", False))

    def _build_sync(self) -> dict:
        from app import db
        with self.app.app_context():
            try:
                return view.build_snapshot(self.app)
            except Exception as exc:
                logger.exception("status readout: snapshot failed")
                try:
                    db.session.rollback()
                except Exception:
                    pass
                return view.error_snapshot(f"{type(exc).__name__}: {exc}")
            finally:
                db.session.remove()

    async def build(self) -> dict:
        async with self._build_lock:
            snap = await asyncio.get_running_loop().run_in_executor(self._executor, self._build_sync)
            self.snapshot = snap
            self.snapshot_at = time.monotonic()
            return snap

    async def current_snapshot(self) -> dict:
        if self.snapshot is None or time.monotonic() - self.snapshot_at > self.refresh_seconds() * 2 + 1:
            return await self.build()
        return self.snapshot

    def _start_refresh(self) -> None:
        self._refresh_task = asyncio.ensure_future(self._refresh_loop())
        self._refresh_task.add_done_callback(self._refresh_done)

    def _refresh_done(self, task) -> None:
        """The refresh task must never end while the server runs: log why, and restart it."""
        if task.cancelled() or self.stopping or self.loop is None or self.loop.is_closed():
            return
        exc = task.exception()
        logger.error("status readout: the refresh task ended (%r); restarting it", exc)
        self.spawn(self.loop.run_in_executor(
            self._executor, lambda: self._event_sync(
                "ERROR", "TERMINAL_REFRESH_FAILED",
                f"status readout over SSH: the refresh stopped ({type(exc).__name__}: {exc}); restarted", True)))
        self.loop.call_later(1.0, self._start_refresh)

    async def _refresh_loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.refresh_seconds())
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            if not self.sessions:
                continue
            try:
                await self.build()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("status readout: refresh failed")
                continue
            for s in list(self.sessions):
                # One viewer's failure (a render bug at its size) ends only that viewer.
                try:
                    s.update()
                except Exception:
                    logger.exception("status readout: update for %s failed; closing that session", s.client)
                    try:
                        s.close("Display error; disconnected.")
                    except Exception:
                        s.closed = True
                        self.sessions.discard(s)

    # ── events ───────────────────────────────────────────────────────────
    def _event_sync(self, level: str, code: str, message: str, persist: bool, **fields) -> None:
        try:
            from app.services.events import event
            with self.app.app_context():
                event(level, code, message, persist=persist, **fields)
        except Exception:
            logger.debug("status readout: event failed", exc_info=True)

    def client_event(self, code: str, client: str, message: str) -> None:
        """INFO event to syslog every time; into the event list at most once a minute
        per client and code, so a reconnecting viewer cannot flood the log panel."""
        now = time.monotonic()
        k = (client, code)
        persist = now - self._last_event.get(k, -1e9) >= CONNECT_EVENT_SECONDS
        if persist:
            self._last_event[k] = now
            if len(self._last_event) > 1000:
                cutoff = now - CONNECT_EVENT_SECONDS
                self._last_event = {kk: v for kk, v in self._last_event.items() if v >= cutoff}
        self.spawn(asyncio.get_running_loop().run_in_executor(
            self._executor, lambda: self._event_sync("INFO", code, message, persist, client=client)))

    def spawn(self, aw) -> None:
        t = asyncio.ensure_future(aw)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)


def _peer(conn) -> str:
    try:
        peer = conn.get_extra_info("peername")
        return str(peer[0]) if peer else "?"
    except Exception:
        return "?"


def _make_classes(asyncssh, owner: StatusServer):
    """The asyncssh server/session classes (asyncssh is imported lazily)."""

    class Server(asyncssh.SSHServer):
        def __init__(self):
            self.conn = None
            self.peer = "?"
            self.channels = 0               # sessions open on this connection
            self._timer = None

        def connection_made(self, conn):
            self.conn = conn
            self.peer = _peer(conn)
            same_ip = sum(1 for c in owner.conns if owner.conn_peer.get(c) == self.peer)
            owner.conns.add(conn)
            owner.conn_peer[conn] = self.peer
            if len(owner.conns) > owner.max_connections or same_ip >= owner.per_ip:
                why = ("too many connections" if len(owner.conns) > owner.max_connections
                       else f"more than {owner.per_ip} connections from one address")
                log_limited(logging.WARNING, ("conns", self.peer),
                            "status readout: %s; closing a new one from %s", why, self.peer)
                owner.loop.call_soon(conn.close)
                return
            self._arm()

        def _arm(self):
            """Close the connection when no session is open on it for NO_SESSION_SECONDS
            (after the login, and again whenever its last session closes)."""
            if self._timer is not None:
                self._timer.cancel()
            self._timer = owner.loop.call_later(NO_SESSION_SECONDS, self._no_session)

        def _no_session(self):
            if self.channels == 0 and self.conn is not None:
                self.conn.close()

        def channel_closed(self):
            self.channels = max(0, self.channels - 1)
            if self.channels == 0 and self.conn is not None:
                self._arm()

        def connection_lost(self, exc):
            owner.conns.discard(self.conn)
            owner.conn_peer.pop(self.conn, None)
            if self._timer is not None:
                self._timer.cancel()

        def begin_auth(self, username):
            return False                    # no authentication: any user name, no password

        def session_requested(self):
            if self.channels >= CHANNELS_PER_CONNECTION:
                log_limited(logging.WARNING, ("chans", self.peer),
                            "status readout: %s opened too many sessions on one connection; refused", self.peer)
                return False
            self.channels += 1
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            # The slot is taken HERE (not when the session starts), so sessions opened at
            # the same moment cannot get past TERMINAL_MAX_SESSIONS.
            if len(owner.sessions) >= owner.max_sessions:
                return BusySession(self)
            sess = StatusSession(self.conn, self)
            owner.sessions.add(sess)
            return sess

        # Everything but a session is refused.
        def connection_requested(self, dest_host, dest_port, orig_host, orig_port):
            return False

        def server_requested(self, listen_host, listen_port):
            return False

        def unix_connection_requested(self, dest_path):
            return False

        def unix_server_requested(self, listen_path):
            return False

    class BusySession(asyncssh.SSHServerSession):
        def __init__(self, server):
            self.server = server
            self.chan = None

        def connection_made(self, chan):
            self.chan = chan

        def connection_lost(self, exc):
            self.server.channel_closed()

        def pty_requested(self, term_type, term_size, term_modes):
            return True

        def shell_requested(self):
            return True

        def exec_requested(self, command):
            return True

        def subsystem_requested(self, subsystem):
            return False

        def session_started(self):
            self.chan.write(f"321Backup status: too many viewers ({owner.max_sessions}) are connected. "
                            "Try again later.\r\n")
            self.chan.exit(1)

    class StatusSession(asyncssh.SSHServerSession):
        def __init__(self, conn, server=None):
            self.conn = conn
            self.server = server
            self.chan = None
            self.client = _peer(conn)
            self.pty = False
            self.command = None
            self.cols, self.rows = 80, 24
            self.unicode = True
            self.wrap = False
            self.paused = False
            self.paused_at = 0.0
            self.log_mode = owner.log_mode()
            self.frozen = None              # the log lines kept while paused
            self.prev: list[str] | None = None
            self._resize = None
            self.closed = False
            self.live = False
            self._in_window = time.monotonic()
            self._in_bytes = 0
            self._in_strikes = 0

        # requests
        def connection_made(self, chan):
            self.chan = chan

        def pty_requested(self, term_type, term_size, term_modes):
            self.pty = True
            return True

        def shell_requested(self):
            return True

        def exec_requested(self, command):
            self.command = command or ""
            return True

        def subsystem_requested(self, subsystem):
            log_limited(logging.INFO, ("subsys", self.client), "status readout: refused subsystem %r from %s",
                        view.clean(str(subsystem))[:40], self.client)
            return False

        def break_received(self, msec):
            self._charge(REQUEST_COST_BYTES)
            return True

        def signal_received(self, signal):
            if self._charge(REQUEST_COST_BYTES):
                return
            if str(signal).upper() in ("INT", "TERM", "HUP", "QUIT"):
                self.close()

        def session_started(self):
            if self.closed:
                return
            owner.sessions.add(self)
            owner.spawn(self._start())

        async def _start(self):
            try:
                chan = self.chan
                username = self.conn.get_extra_info("username") if self.conn else None
                env = {}
                try:
                    env = dict(chan.get_environment() or {})
                except Exception:
                    pass
                term = chan.get_terminal_type()
                self.unicode = not wants_ascii(term, env, username, owner.force_ascii())
                if not self.pty or self.command is not None:
                    snap = await owner.current_snapshot()
                    note = ("This is a read-only status readout: commands are not run. "
                            if self.command else "")
                    text = view.plain_text(snap, 120, 34, unicode=self.unicode)
                    chan.write(text.replace("\n", "\r\n") if self.pty else text)
                    chan.write(f"{note}For the live view: ssh -t -p {owner.port} status@<host>\r\n"
                               if self.pty else f"{note}For the live view: ssh -t -p {owner.port} status@<host>\n")
                    owner.sessions.discard(self)
                    self.closed = True
                    chan.exit(0)
                    return
                size = chan.get_terminal_size()
                self._set_size(size[0], size[1])
                self.live = True
                owner.client_event("TERMINAL_CONNECT", self.client,
                                   f"status readout: {self.client} connected "
                                   f"({safe_term(term)} {self.cols}x{self.rows})")
                snap = await owner.current_snapshot()
                if self.closed:
                    return
                self._write(ENTER)
                self.redraw(full=True, snap=snap)
            except Exception:
                logger.exception("status readout: session start failed (%s)", self.client)
                self.close()

        # input
        def _charge(self, nbytes: int) -> bool:
            """Count input (keys, and window-change/signal/break requests) against the
            flood budget. True when the client was disconnected for flooding."""
            if self.closed:
                return True
            now = time.monotonic()
            if now - self._in_window >= 1.0:
                self._in_strikes = self._in_strikes + 1 if self._in_bytes > INPUT_BYTES_PER_SECOND else 0
                self._in_window, self._in_bytes = now, 0
            self._in_bytes += nbytes
            if self._in_bytes > INPUT_BYTES_PER_SECOND * 4 or self._in_strikes >= 2:
                log_limited(logging.WARNING, ("flood", self.client),
                            "status readout: %s sent too much input; disconnected", self.client)
                self.close("Too much input; disconnected.")
                return True
            return False

        def data_received(self, data, datatype):
            if self._charge(len(data)) or not self.live:
                return
            for ch in data[:64]:
                if ch in ("q", "Q", "\x03", "\x04"):
                    self.close()
                    return
                if ch in ("p", "P"):
                    self.set_paused(not self.paused)
                    self.redraw()
                elif ch in ("w", "W"):
                    self.wrap = not self.wrap
                    self.redraw()
                elif ch in ("l", "L"):
                    modes = view.LOG_MODES
                    self.log_mode = modes[(modes.index(self.log_mode) + 1) % len(modes)]
                    if self.log_mode == "off":
                        self.set_paused(False)
                    self.redraw(full=True)

        def set_paused(self, on: bool) -> None:
            """Pausing freezes only the log panel (to read it); the bays, their SAFE TO
            REMOVE / DO NOT REMOVE badges and the alerts stay live. It ends by itself
            after PAUSE_SECONDS."""
            self.paused = on
            self.paused_at = time.monotonic() if on else 0.0
            self.frozen = list((owner.snapshot or {}).get("events") or []) if on else None

        def eof_received(self):
            self.close()
            return False

        def terminal_size_changed(self, width, height, pixwidth, pixheight):
            if self._charge(REQUEST_COST_BYTES):
                return
            self._set_size(width, height)
            # Coalesced: a burst of window changes (dragging the window edge, or a client
            # sending them on purpose) costs one redraw per RESIZE_DELAY.
            if self.live and self._resize is None:
                self._resize = owner.loop.call_later(RESIZE_DELAY, self._resized)

        def _resized(self):
            self._resize = None
            self.redraw(full=True)

        def connection_lost(self, exc):
            was_live = self.live and not self.closed
            self.closed = True
            owner.sessions.discard(self)
            if self._resize is not None:
                self._resize.cancel()
                self._resize = None
            if self.server is not None:
                self.server.channel_closed()
                self.server = None
            if was_live or self.live:
                self.live = False
                try:
                    owner.client_event("TERMINAL_DISCONNECT", self.client,
                                       f"status readout: {self.client} disconnected")
                except RuntimeError:
                    pass

        # output
        def _set_size(self, cols, rows):
            self.cols = max(1, min(int(cols or 80), view.MAX_COLS))
            self.rows = max(1, min(int(rows or 24), view.MAX_ROWS))

        def _unsent(self) -> int:
            """Output not yet taken by the client: in the channel (when the client's SSH
            window is full) plus in the socket buffer (a client that advertises a huge
            window and then stops reading leaves everything there)."""
            n = 0
            try:
                n += self.chan.get_write_buffer_size() if self.chan is not None else 0
            except Exception:
                pass
            t = getattr(self.conn, "_transport", None)
            try:
                n += t.get_write_buffer_size() if t is not None else 0
            except Exception:
                pass
            return n

        def _too_slow(self) -> bool:
            if self._unsent() <= SLOW_CLIENT_BYTES:
                return False
            log_limited(logging.WARNING, ("slow", self.client),
                        "status readout: %s is not reading; disconnected", self.client)
            self.closed = True
            owner.sessions.discard(self)
            try:
                self.conn.abort()           # drops the buffered output at once
            except Exception:
                pass
            return True

        def _write(self, data: str) -> None:
            if self.closed or self.chan is None:
                return
            try:
                if self._too_slow():
                    return
                self.chan.write(data)
            except Exception:
                self.closed = True

        def update(self):
            if self.paused and time.monotonic() - self.paused_at >= PAUSE_SECONDS:
                self.set_paused(False)
            if self.live:
                self.redraw()

        def redraw(self, full: bool = False, snap: dict | None = None):
            if self.closed or not self.live or self._too_slow():
                return
            snap = snap or owner.snapshot
            if snap is None:
                return
            if self.paused and self.frozen is not None:
                snap = dict(snap, events=self.frozen)
            lines = view.render(snap, self.cols, self.rows, unicode=self.unicode, wrap=self.wrap,
                                paused=self.paused, log=self.log_mode)
            out = []
            if full or self.prev is None or len(self.prev) != len(lines):
                out.append("\x1b[0m\x1b[2J")
                prev = [None] * len(lines)
            else:
                prev = self.prev
            for i, ln in enumerate(lines):
                if ln != prev[i]:
                    out.append(f"\x1b[{i + 1};1H{ln}")
            self.prev = lines
            if out:
                self._write("".join(out))

        def close(self, message: str = ""):
            if self.closed:
                return
            chan = self.chan
            if self.live:
                self._write(LEAVE + (message + "\r\n" if message else "") + "Disconnected from the 321Backup status readout.\r\n")
            elif message:
                self._write(message + "\r\n")
            self.closed = True
            owner.sessions.discard(self)
            if self._resize is not None:
                self._resize.cancel()
                self._resize = None
            try:
                if chan is not None:
                    chan.exit(0)
            except Exception:
                pass

    return Server, StatusSession, BusySession


# ── Module API (create_app, the watchdog, alerts) ─────────────────────────

_server: StatusServer | None = None
_lock = threading.Lock()
_atexit = False
_wanted = None                  # the app, while the readout should be running (TERMINAL_SSH_PORT > 0)
_last_attempt = 0.0
_reported: tuple | None = None  # (message, monotonic time) of the last persisted start failure


def _clear_reported() -> None:
    global _reported
    _reported = None


def host_key_path(app) -> str:
    from config import BASE_DIR
    return app.config.get("TERMINAL_HOST_KEY") or str(BASE_DIR / "data" / "ssh_host_key")


def _start_locked(app) -> StatusServer | None:
    global _server, _atexit, _last_attempt
    port = _int_cfg(app, "TERMINAL_SSH_PORT", 5322, 0, 65535)
    bind = str(app.config.get("TERMINAL_BIND") or "0.0.0.0")
    if not app.config.get("PRODUCTION") and "TERMINAL_BIND" not in os.environ:
        bind = "127.0.0.1"          # development: local only, like run.py
    _last_attempt = time.monotonic()
    srv = StatusServer(app, bind=bind, port=port,
                       host_key_path=host_key_path(app),
                       max_sessions=_int_cfg(app, "TERMINAL_MAX_SESSIONS", 8, 1, 64),
                       listen_retry_seconds=LISTEN_RETRY_SECONDS)
    srv.start()
    _server = srv
    if not _atexit:
        atexit.register(stop)
        _atexit = True
    return srv


def start(app) -> StatusServer | None:
    """Start the readout if TERMINAL_SSH_PORT is set (idempotent). Never raises: when the
    port is taken (or anything else fails) the error is logged and the app runs on; a
    port in use is tried again for LISTEN_RETRY_SECONDS, and the watchdog (check())
    restarts a readout that is off."""
    global _wanted
    try:
        port = _int_cfg(app, "TERMINAL_SSH_PORT", 5322, 0, 65535)
        if port == 0:
            logger.info("status readout over SSH is off (TERMINAL_SSH_PORT=0)")
            return None
        with _lock:
            _wanted = app
            if _server is not None and (_server.running or _server.retrying):
                return _server
            return _start_locked(app)
    except Exception:
        logger.exception("status readout over SSH could not start; 321Backup keeps running")
        return None


def stop() -> None:
    global _server, _wanted
    with _lock:
        srv, _server = _server, None
        _wanted = None
        _clear_reported()
    if srv is not None:
        srv.stop()


def server() -> StatusServer | None:
    return _server


def problem() -> str | None:
    """Why the readout is off although it should run (for the alert banner), else None."""
    app, srv = _wanted, _server
    if app is None:
        return None
    if srv is not None and srv.running:
        return None
    if srv is not None and srv.retrying:
        return f"The status readout over SSH is not available yet: {srv.error}"
    why = (srv.error if srv is not None and srv.error else "it is not running")
    return (f"The status readout over SSH is off: {why}. 321Backup tries to start it again every "
            f"{RESTART_SECONDS // 60} minutes; the web pages are not affected.")


def check(app=None) -> str | None:
    """Watchdog pass: restart the readout when it should run but does not (its thread
    died, or the port was still taken after LISTEN_RETRY_SECONDS). At most every
    RESTART_SECONDS. Returns what was done, or None."""
    from app.services.events import event
    with _lock:
        app = _wanted
        srv = _server
        if app is None or (srv is not None and (srv.running or srv.retrying)):
            return None
        if time.monotonic() - _last_attempt < RESTART_SECONDS:
            return None
        was_running = srv is not None and srv.was_running
        if srv is not None:
            srv.stop(timeout=5)
        try:
            new = _start_locked(app)
        except Exception:
            logger.exception("status readout: restart failed")
            return None
    if new is not None and new.running:
        msg = (f"the status readout over SSH {'had stopped' if was_running else 'was off'}; "
               f"it was started again on port {new.port}")
        try:
            with app.app_context():
                event("WARNING" if was_running else "INFO", "TERMINAL_RESTARTED", msg)
        except Exception:
            logger.debug("status readout: event failed", exc_info=True)
        return msg
    return None
