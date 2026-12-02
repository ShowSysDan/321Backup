#!/usr/bin/env python3
"""
321Backup soak test: memory and resource leaks under a long, busy run.

Not part of the normal pytest run. Run it by hand (as root on a dev box, like the
rest of the suite, because the throwaway PostgreSQL cluster runs as ``pgtest``):

    ./venv/bin/python tests/soak/soak.py --minutes 10

or through pytest (skipped unless RUN_SOAK=1):

    RUN_SOAK=1 SOAK_MINUTES=10 ./venv/bin/python -m pytest -q tests/soak -s

What it does
------------
1. Builds a private world in a temp folder: a PostgreSQL 16 cluster with the demo
   databases, demo night folders and refresh log (tests/make_demo_data.py), a
   temp SQLite app database, simulated dock drives, a dummy Uptime Kuma push
   server and a UDP+TCP syslog sink (same port number).
2. Starts the app the way production does: gunicorn ``--workers 1 --worker-class
   gthread`` (``--threads 4`` here), FLASK_ENV=production, with every locked setting
   given in the environment (ALLOW_SIM_BACKEND=1 for the simulated dock).
3. Initializes the drives through the API, then for ``--minutes`` hammers it:
   dashboard + /api/status + /api/devices polling at UI rate (several "tabs") and
   flat out, every page, drive pulls and re-inserts (some while busy), sync / scrub
   / source-check / verify-restore jobs, explorer TOC, file lists and CSV exports
   (some aborted mid-stream), settings PUTs that re-apply syslog (udp <-> tcp) and
   reschedule, the syslog and Kuma test buttons (Kuma answers 200, 404 and 302),
   refused locked-setting PUTs, the refresh hold, and new (older) source nights so
   syncs copy and prune for real (older extras are deleted again, so the data set
   stays about the same size; --keep-extra-nights 0 lets it grow).
4. Samples the gunicorn worker every ``--sample`` seconds: RSS, open fds (by kind),
   threads, child processes and zombies, the SQLite files and table row counts.
5. Quiets down (load stopped, job queue drained) at the start and at the end and
   compares the two idle states; fits a slope to the loaded samples after warm-up.
6. Checks the gunicorn log for ResourceWarning / tracebacks, the dock for drives
   left mounted, and runs the real trimming code on the soak database.

Exit status 0 = no leak found; 1 = a check failed (the report says which).

Hunting a leak: ``--only jobs,dock`` runs only some load parts, ``--diagnose`` runs
tracemalloc in the worker and reports what grew between the two idle points (Python
objects by line, object counts by type, threads, glibc malloc in use vs. kept), and
``--keep`` keeps the work folder (gunicorn.log, the SQLite DB, samples.json).

Status readout over SSH (app/services/terminal.py): ``--ssh-sessions N`` (default 4)
viewers stay connected (resizing, pressing w/p) and ``--ssh-churn W`` (default 3)
workers connect and disconnect in every way (q, dropped connection, exec, no PTY, sftp,
kill -9 of a client process, SIGSTOP then kill, TCP reset, half handshakes), see
tests/soak/ssh_load.py; ``--ssh-sessions 0`` turns the readout off (TERMINAL_SSH_PORT=0)
for a baseline. The "smart" load part reads SMART (simulated) every few seconds. At the
end, with viewers connected (one of them stopped), gunicorn gets SIGTERM: the report
says how long the stop took, whether viewers got the goodbye line, and whether a new
gunicorn started straight away gets the SSH port back; then a SIGHUP (gunicorn reload)
checks the readout survives a worker replacement.
"""
from __future__ import annotations

import argparse
import http.client
import http.server
import json
import os
import random
import secrets
import shutil
import signal
import socket
import socketserver
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections import Counter
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "tests"))
sys.path.insert(0, ROOT)

import make_demo_data as demo  # noqa: E402

PG_BIN = os.environ.get("TEST_PG_BIN", "/usr/lib/postgresql/16/bin")
MiB = 1024 * 1024
DRIVES = ("Soak-A", "Soak-B", "Soak-C")


def log(msg: str) -> None:
    print(f"[soak {time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ── Dummy Kuma + syslog sinks ────────────────────────────────────────────

class _KumaHandler(http.server.BaseHTTPRequestHandler):
    hits = Counter()

    def do_GET(self):  # noqa: N802
        status = "up" if "status=up" in self.path else "down"
        _KumaHandler.hits[status] += 1
        n = sum(_KumaHandler.hits.values())
        if n % 7 == 0:                      # redirects are never followed (SSRF-1)
            _KumaHandler.hits["answered_302"] += 1
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        code, body = (404, b'{"ok":false,"msg":"Monitor not found or not active."}') if n % 5 == 0 \
            else (200, b'{"ok":true}')
        if code != 200:
            _KumaHandler.hits[f"answered_{code}"] += 1
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class SyslogSink:
    """UDP and TCP listeners on one port number; counts messages and TCP connections."""

    def __init__(self):
        self.udp_msgs = 0
        self.tcp_msgs = 0
        self.tcp_conns = 0
        self.tcp_open = 0
        self._stop = False
        for _ in range(50):
            port = demo.free_port()
            try:
                self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.udp.bind(("127.0.0.1", port))
                self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.tcp.bind(("127.0.0.1", port))
                self.tcp.listen(64)
                self.port = port
                break
            except OSError:
                for s in (self.udp, self.tcp):
                    s.close()
        else:
            raise RuntimeError("no free port for the syslog sink")
        self.udp.settimeout(0.5)
        self.tcp.settimeout(0.5)
        threading.Thread(target=self._udp_loop, daemon=True).start()
        threading.Thread(target=self._tcp_loop, daemon=True).start()

    def _udp_loop(self):
        while not self._stop:
            try:
                self.udp.recvfrom(65536)
                self.udp_msgs += 1
            except (socket.timeout, OSError):
                continue

    def _tcp_loop(self):
        while not self._stop:
            try:
                conn, _ = self.tcp.accept()
            except (socket.timeout, OSError):
                continue
            self.tcp_conns += 1
            threading.Thread(target=self._tcp_conn, args=(conn,), daemon=True).start()

    def _tcp_conn(self, conn):
        self.tcp_open += 1
        try:
            with conn:
                conn.settimeout(1)
                while not self._stop:
                    try:
                        data = conn.recv(65536)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    self.tcp_msgs += data.count(b"\n")
        except OSError:
            pass
        finally:
            self.tcp_open -= 1

    def close(self):
        self._stop = True
        for s in (self.udp, self.tcp):
            try:
                s.close()
            except OSError:
                pass


# ── HTTP client ──────────────────────────────────────────────────────────

class Client:
    """One keep-alive connection per thread (like a browser tab); reconnects on error."""

    stats: Counter = Counter()
    errors: list = []
    _lock = threading.Lock()

    def __init__(self, port: int):
        self.port = port
        self.conn: http.client.HTTPConnection | None = None

    def _note(self, method, path, status, detail=""):
        key = path.split("?")[0]
        for part in key.split("/"):
            if part.isdigit():
                key = key.replace("/" + part, "/<id>")
        with Client._lock:
            Client.stats[f"{status // 100}xx"] += 1
            Client.stats[f"{method} {key}"] += 1
            if status >= 500 or status == 0:
                Client.errors.append(f"{method} {path} -> {status} {detail[:300]}")

    def request(self, method: str, path: str, body=None, *, timeout: float = 120):
        headers = {"Host": f"127.0.0.1:{self.port}", "Accept": "application/json, text/html"}
        data = None
        if body is not None or method in ("POST", "PUT", "PATCH", "DELETE"):
            data = json.dumps(body if body is not None else {}).encode()
            headers["Content-Type"] = "application/json"
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        for attempt in (1, 2):
            try:
                if self.conn is None:
                    self.conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
                self.conn.request(method, path, body=data, headers=headers)
                resp = self.conn.getresponse()
                raw = resp.read()
                self._note(method, path, resp.status, raw.decode("utf-8", "replace"))
                if resp.getheader("Connection", "").lower() == "close":
                    self.close()
                ctype = resp.getheader("Content-Type", "")
                if "json" in ctype:
                    try:
                        return resp.status, json.loads(raw)
                    except ValueError:
                        return resp.status, None
                return resp.status, raw
            except (OSError, http.client.HTTPException) as exc:
                self.close()
                if attempt == 2:
                    self._note(method, path, 0, f"{type(exc).__name__}: {exc}")
                    return 0, None
        return 0, None

    def abort_stream(self, path: str, read_bytes: int = 2048) -> int:
        """GET, read a little of the body, then drop the connection (client went away)."""
        try:
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
            c.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
            r = c.getresponse()
            st = r.status
            r.read(read_bytes) if st == 200 else r.read()
            self._note("GET", path + " (aborted)", st)
            sock = c.sock
            if sock is not None:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
            c.close()
            return st
        except (OSError, http.client.HTTPException):
            return 0

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None


# ── Process sampling ─────────────────────────────────────────────────────

def _children(pid: int) -> list[int]:
    out = []
    try:
        for tid in os.listdir(f"/proc/{pid}/task"):
            with open(f"/proc/{pid}/task/{tid}/children") as fh:
                out += [int(x) for x in fh.read().split()]
    except OSError:
        pass
    return out


def _proc_state(pid: int) -> tuple[str, str]:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            raw = fh.read()
        comm = raw[raw.index("(") + 1:raw.rindex(")")]
        state = raw[raw.rindex(")") + 2]
        return state, comm
    except (OSError, ValueError):
        return "?", "?"


SSH_PORT = 0          # set by main(): the readout's port, for counting its sockets


def _tcp_inodes(port: int) -> tuple[set, set]:
    """Socket inodes on ``port``: (listening, other) from /proc/net/tcp{,6}."""
    listen, other = set(), set()
    if not port:
        return listen, other
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name) as fh:
                next(fh)
                for line in fh:
                    f = line.split()
                    if int(f[1].rsplit(":", 1)[1], 16) == port:
                        (listen if f[3] == "0A" else other).add(f[9])
        except (OSError, StopIteration, ValueError, IndexError):
            pass
    return listen, other


def sample_proc(pid: int) -> dict:
    s: dict = {}
    try:
        with open(f"/proc/{pid}/stat") as fh:
            raw = fh.read()
        fields = raw[raw.rindex(")") + 2:].split()
        s["cpu_s"] = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        pass
    with open(f"/proc/{pid}/status") as fh:
        for line in fh:
            k, _, v = line.partition(":")
            if k in ("VmRSS", "VmHWM", "VmSize", "RssAnon"):
                s[k] = int(v.split()[0])          # kB
            elif k == "Threads":
                s["threads"] = int(v)
    kinds = Counter()
    targets: list[str] = []
    ssh_listen, ssh_other = _tcp_inodes(SSH_PORT)
    s["ssh_listen"] = s["ssh_conns"] = 0
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            targets.append(target if not target.startswith(("socket:", "pipe:")) else target.split(":")[0])
            if target.startswith("socket:"):
                kinds["socket"] += 1
                ino = target[8:-1]
                if ino in ssh_listen:
                    s["ssh_listen"] += 1
                elif ino in ssh_other:
                    s["ssh_conns"] += 1
            elif target.startswith("pipe:"):
                kinds["pipe"] += 1
            elif target.startswith("anon_inode:"):
                kinds["anon"] += 1
            elif target.startswith("/dev/"):
                kinds["dev"] += 1
            else:
                kinds["file"] += 1
    except OSError:
        pass
    s["fds"] = sum(kinds.values())
    s["fd_targets"] = targets
    s["fd_kinds"] = dict(kinds)
    kids = _children(pid)
    s["children"] = len(kids)
    s["zombies"] = [k for k in kids if _proc_state(k)[0] == "Z"]
    s["child_comms"] = sorted(_proc_state(k)[1] for k in kids)
    return s


def sample_db(db_path: str) -> dict:
    out = {"db_bytes": 0}
    for suffix in ("", "-wal", "-shm"):
        try:
            out["db_bytes"] += os.path.getsize(db_path + suffix)
        except OSError:
            pass
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            for table in ("events", "jobs", "job_logs", "drive_nights"):
                try:
                    out[table] = con.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                except sqlite3.Error:
                    out[table] = None
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return out


class Sampler(threading.Thread):
    def __init__(self, pid: int, db_path: str, every: float):
        super().__init__(daemon=True, name="sampler")
        self.pid, self.db_path, self.every = pid, db_path, every
        self.samples: list[dict] = []
        self.phase = "setup"
        self._stop = threading.Event()
        self.t0 = time.monotonic()

    def take(self) -> dict:
        s = {"t": time.monotonic() - self.t0, "phase": self.phase}
        s.update(sample_proc(self.pid))
        s.update(sample_db(self.db_path))
        self.samples.append(s)
        return s

    def run(self):
        while not self._stop.wait(self.every):
            try:
                self.take()
            except Exception:
                log("sampler: " + traceback.format_exc(limit=1))

    def stop(self):
        self._stop.set()


# ── World ────────────────────────────────────────────────────────────────

class World:
    def __init__(self, base: str, nights: int):
        self.base = base
        self.pg = demo.PgCluster(PG_BIN, os.path.join(base, "pg"), demo.free_port())
        self.pg.init()
        self.pg.start()
        self.paths = demo.build_demo(os.path.join(base, "demo"), self.pg, nights)
        self.template = os.path.join(base, "demo", ".dump-template")
        self.runs = [(date.today() - timedelta(days=i), "done") for i in range(nights - 1, -1, -1)]
        self.oldest = date.today() - timedelta(days=nights - 1)
        self.night_bytes = _tree_size(os.path.join(self.paths["SOURCE_ROOT"], date.today().isoformat()))
        self.sim_root = self.paths["SIM_DRIVE_ROOT"]
        # Room for about five nights after the 10% reserve: syncs prune for real.
        self.drive_bytes = int(self.night_bytes * 5 / 0.9) + 256 * 1024
        for name in DRIVES:
            d = os.path.join(self.sim_root, name.lower())
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "size_bytes"), "w") as fh:
                fh.write(str(self.drive_bytes))
            with open(os.path.join(d, "model"), "w") as fh:
                fh.write("Soak SSD")
        self.lock = threading.Lock()
        self.added: list[date] = []

    def add_older_night(self, keep_extra: int = 2) -> tuple[str, str | None]:
        """Add a night older than all others; delete the oldest extra one beyond
        ``keep_extra`` (headset keeps a fixed number of nights, so the data set stays
        about the same size and RSS growth is not just more data)."""
        with self.lock:
            self.oldest -= timedelta(days=1)
            n = self.oldest
            demo.make_night(self.template, self.paths["SOURCE_ROOT"], n, script_sums=bool(n.day % 2))
            self.runs.insert(0, (n, "done"))
            self.added.append(n)
            gone = None
            if keep_extra and len(self.added) > keep_extra:
                old = self.added.pop(0)
                shutil.rmtree(os.path.join(self.paths["SOURCE_ROOT"], old.isoformat()), ignore_errors=True)
                gone = old.isoformat()
            demo.write_refresh_log(self.paths["REFRESH_LOG"], self.runs, self.paths["SOURCE_ROOT"])
            return n.isoformat(), gone

    def stop(self):
        self.pg.stop()


def _tree_size(path: str) -> int:
    total = 0
    for dp, _d, files in os.walk(path):
        for f in files:
            total += os.path.getsize(os.path.join(dp, f))
    return total


def free_port_pair() -> int:
    return demo.free_port()


# ── Load ─────────────────────────────────────────────────────────────────

class Load:
    PAGES = ["/", "/drives", "/nights", "/jobs", "/verify", "/restore", "/settings",
             "/api/status", "/api/devices", "/api/drives", "/api/nights", "/api/jobs",
             "/api/events?limit=50", "/api/settings", "/api/verify", "/api/hold"]

    def __init__(self, port: int, world: World, rng: random.Random):
        self.port, self.world, self.rng = port, world, rng
        self.stop = threading.Event()
        self.threads: list[threading.Thread] = []
        self.counts = Counter()
        self.drive_ids: dict[str, int] = {}
        self.out: dict[str, str] = {}          # drive name → hidden dir while "pulled"
        self.tables: list[tuple[str, str, str]] = []   # (db, schema, table) with data
        self.keep_extra = 2

    def spawn(self, fn, *args, name=None):
        t = threading.Thread(target=self._guard, args=(fn, *args), daemon=True, name=name or fn.__name__)
        t.start()
        self.threads.append(t)

    def _guard(self, fn, *args):
        try:
            fn(*args)
        except Exception:
            log(f"load thread {fn.__name__} crashed:\n{traceback.format_exc()}")
            self.counts["load_thread_crash"] += 1

    def sleep(self, s: float) -> bool:
        return self.stop.wait(s)

    # Pollers ---------------------------------------------------------------
    def ui_tab(self, idx: int):
        """A dashboard tab: status + devices every 5 s, full page and events now and then."""
        c = Client(self.port)
        n = 0
        while not self.sleep(5 + self.rng.random()):
            c.request("GET", "/api/status")
            c.request("GET", "/api/devices")
            n += 1
            if n % 3 == 0:
                c.request("GET", "/api/events?limit=15")
            if n % 6 == idx % 6:
                c.request("GET", self.rng.choice(["/", "/drives", "/jobs", "/nights"]))
        c.close()

    def hammer(self, fresh_connections: bool):
        """Flat-out polling of every page and read endpoint."""
        c = Client(self.port)
        while not self.stop.is_set():
            c.request("GET", self.rng.choice(self.PAGES))
            if self.drive_ids and self.rng.random() < 0.2:
                c.request("GET", f"/drives/{self.rng.choice(list(self.drive_ids.values()))}")
                c.request("GET", f"/api/drives/{self.rng.choice(list(self.drive_ids.values()))}")
            if self.rng.random() < 0.05:
                _st, js = c.request("GET", "/api/jobs?limit=5")
                if isinstance(js, dict) and js.get("jobs"):
                    jid = js["jobs"][0]["id"]
                    c.request("GET", f"/api/jobs/{jid}")
                    c.request("GET", f"/jobs/{jid}")
            if fresh_connections:
                c.close()
            self.counts["hammer"] += 1
            time.sleep(0.02)
        c.close()

    # Dock ------------------------------------------------------------------
    def _drive_states(self, c: Client) -> dict:
        st, js = c.request("GET", "/api/drives")
        if st != 200 or not isinstance(js, dict):
            return {}
        return {d["name"]: d for d in js.get("drives", [])}

    def dock(self):
        """Pull a drive and put it back. Mostly when it is safe; sometimes regardless."""
        c = Client(self.port)
        while not self.sleep(self.rng.uniform(20, 35)):
            states = self._drive_states(c)
            name = self.rng.choice(DRIVES)
            d = states.get(name)
            if d is None or name in self.out:
                continue
            reckless = self.rng.random() < 0.2
            if not reckless and not d.get("safe_to_remove"):
                self.counts["pull_skipped_busy"] += 1
                continue
            src = os.path.join(self.world.sim_root, name.lower())
            hidden = os.path.join(self.world.sim_root, f".{name.lower()}-out")
            try:
                os.rename(src, hidden)
            except OSError:
                continue
            self.out[name] = hidden
            self.counts["pull_reckless" if reckless else "pull_safe"] += 1
            if self.sleep(self.rng.uniform(6, 15)):
                os.rename(hidden, src)
                self.out.pop(name, None)
                break
            # A pulled-while-mounted sim drive keeps its .mounted marker (a real drive
            # would come back unmounted): the app sees it as left mounted, as after a crash.
            os.rename(hidden, src)
            self.out.pop(name, None)
            self.counts["reinsert"] += 1
        c.close()

    # Jobs ------------------------------------------------------------------
    def jobs(self):
        c = Client(self.port)
        n = 0
        while not self.sleep(self.rng.uniform(8, 14)):
            n += 1
            ids = list(self.drive_ids.values())
            r = self.rng.random()
            if r < 0.35 and ids:
                c.request("POST", f"/api/drives/{self.rng.choice(ids)}/sync", {})
            elif r < 0.55 and ids:
                c.request("POST", f"/api/drives/{self.rng.choice(ids)}/scrub", {})
            elif r < 0.75:
                c.request("POST", "/api/source/check", {})
            elif r < 0.8 and ids:
                c.request("POST", f"/api/drives/{self.rng.choice(ids)}/fsck", {})
            elif r < 0.85 and ids:
                c.request("POST", f"/api/drives/{self.rng.choice(ids)}/eject", {})
            elif r < 0.9:
                # Queue something and cancel it again.
                if ids:
                    st, js = c.request("POST", f"/api/drives/{self.rng.choice(ids)}/scrub", {})
                    if st == 202 and isinstance(js, dict):
                        c.request("POST", f"/api/jobs/{js['job']['id']}/cancel", {})
                        self.counts["cancel"] += 1
            if n % 12 == 0:
                c.request("POST", "/api/verify/run", {})
                self.counts["verify"] += 1
            self.counts["job_req"] += 1
        c.close()

    def nights(self):
        """A new (older) night now and then: syncs copy and prune for real."""
        while not self.sleep(self.rng.uniform(70, 100)):
            n, gone = self.world.add_older_night(self.keep_extra)
            self.counts["night_added"] += 1
            log(f"added source night {n}" + (f", removed {gone}" if gone else ""))

    # Explorer --------------------------------------------------------------
    def explorer(self):
        c = Client(self.port)
        today = date.today().isoformat()
        while not self.sleep(self.rng.uniform(3, 7)):
            ids = list(self.drive_ids.values())
            drive_q = f"&drive_id={self.rng.choice(ids)}" if ids and self.rng.random() < 0.5 else ""
            db = self.rng.choice(demo.DATABASES)
            st, js = c.request("GET", f"/api/explore/toc?night={today}&db={db}{drive_q}")
            self.counts[f"toc_{st}"] += 1
            if st == 200 and isinstance(js, dict) and not self.tables:
                for sch in js.get("tree", []):
                    for t in (sch.get("objects") or {}).get("TABLE", []):
                        if t.get("has_data"):
                            self.tables.append((db, sch["schema"], t["name"]))
            c.request("GET", f"/api/explore/files?night={today}{drive_q}")
            c.request("GET", f"/nights/{today}")
            if self.tables:
                tdb, sch, tbl = self.rng.choice(self.tables)
                from urllib.parse import quote
                path = (f"/api/explore/csv?night={today}&db={tdb}&schema={quote(sch)}"
                        f"&table={quote(tbl)}{drive_q}")
                if self.rng.random() < 0.3:
                    st = c.abort_stream(path, read_bytes=64)
                    self.counts[f"csv_abort_{st}"] += 1
                else:
                    st, _ = c.request("GET", path)
                    self.counts[f"csv_{st}"] += 1
        c.close()

    # Settings / alerts -----------------------------------------------------
    def settings(self):
        c = Client(self.port)
        n = 0
        while not self.sleep(self.rng.uniform(4, 8)):
            n += 1
            body = {"SYSLOG_PROTOCOL": "tcp" if n % 2 else "udp",
                    "SYSLOG_FORMAT": "rfc3164" if n % 3 == 0 else "rfc5424"}
            if n % 4 == 0:
                body["KUMA_HEARTBEAT_MINUTES"] = str(1 + n % 2)       # reschedule
            if n % 5 == 0:
                body["SYSLOG_ENABLED"] = "false"
            elif n % 5 == 1:
                body["SYSLOG_ENABLED"] = "true"
            c.request("PUT", "/api/settings", body)
            c.request("POST", "/api/settings/syslog/test", {})
            c.request("POST", "/api/settings/kuma/test", {})
            if n % 6 == 0:
                c.request("PUT", "/api/settings", {"SOURCE_ROOT": "/tmp"})   # refused (event)
            if n % 10 == 0:
                c.request("POST", "/api/hold", {"on": True, "reason": "soak"})
                c.request("POST", "/api/hold", {"on": False})
            self.counts["settings"] += 1
        c.request("PUT", "/api/settings", {"SYSLOG_ENABLED": "true", "SYSLOG_PROTOCOL": "udp"})
        c.close()

    # SMART (simulated) ------------------------------------------------------
    def smart(self):
        """Read SMART now and then (as the drive page's button does), and the history."""
        c = Client(self.port)
        while not self.sleep(self.rng.uniform(4, 9)):
            ids = list(self.drive_ids.values())
            if not ids:
                continue
            did = self.rng.choice(ids)
            r = self.rng.random()
            if r < 0.6:
                st, _ = c.request("POST", f"/api/drives/{did}/health/read", {})
                self.counts[f"smart_read_{st}"] += 1
            elif r < 0.8:
                st, _ = c.request("POST", "/api/devices/health/read",
                                  {"device_key": self.rng.choice(DRIVES).lower()})
                self.counts[f"smart_device_read_{st}"] += 1
            st, _ = c.request("GET", f"/api/drives/{did}/health?days=30")
            self.counts[f"smart_history_{st}"] += 1
        c.close()

    # SSH status readout ------------------------------------------------------
    def ssh(self):
        """Viewers that stay (hold) and viewers that come and go (churn), in child processes."""
        if not self.ssh_port:
            return
        script = os.path.join(HERE, "ssh_load.py")
        long_run = 3600 * 24
        procs = []
        if self.ssh_sessions:
            procs.append(subprocess.Popen([sys.executable, script, "hold", str(self.ssh_port),
                                           str(self.ssh_sessions), str(long_run)],
                                          stdout=subprocess.PIPE, text=True))
        if self.ssh_churn:
            procs.append(subprocess.Popen([sys.executable, script, "churn", str(self.ssh_port),
                                           str(self.ssh_churn), str(long_run)]
                                          + (["long"] if self.ssh_long_stall else []),
                                          stdout=subprocess.PIPE, text=True))
        self.stop.wait()
        for p in procs:
            p.send_signal(signal.SIGTERM)
        for p in procs:
            try:
                out, _ = p.communicate(timeout=150)
            except subprocess.TimeoutExpired:
                p.kill()
                out, _ = p.communicate()
                self.counts["ssh_load_killed"] += 1
            for line in (out or "").splitlines():
                try:
                    js = json.loads(line)
                except ValueError:
                    continue
                self.ssh_results.append(js)
                for k, v in js.get("counts", {}).items():
                    self.counts["ssh_" + k] += v

    PARTS = ("tabs", "hammer", "dock", "jobs", "nights", "explorer", "settings", "smart", "ssh")
    ssh_port = 0
    ssh_sessions = 0
    ssh_churn = 0
    ssh_long_stall = False

    def start(self, fast_threads: int, tabs: int, parts=PARTS):
        if "tabs" in parts:
            for i in range(tabs):
                self.spawn(self.ui_tab, i, name=f"tab{i}")
        if "hammer" in parts:
            for i in range(fast_threads):
                self.spawn(self.hammer, i % 2 == 1, name=f"hammer{i}")
        self.ssh_results: list[dict] = []
        for fn in (self.dock, self.jobs, self.nights, self.explorer, self.settings, self.smart, self.ssh):
            if fn.__name__ in parts:
                self.spawn(fn)

    def finish(self):
        self.stop.set()
        for t in self.threads:
            t.join(timeout=180)
        # Put back anything still pulled.
        for name, hidden in list(self.out.items()):
            try:
                os.rename(hidden, os.path.join(self.world.sim_root, name.lower()))
            except OSError:
                pass
        self.out.clear()


# ── Helpers ──────────────────────────────────────────────────────────────

def wait_for(cond, timeout: float, every: float = 1.0, what: str = "") -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if cond():
                return True
        except Exception:
            pass
        time.sleep(every)
    if what:
        log(f"timed out waiting for {what}")
    return False


def jobs_idle(c: Client) -> bool:
    st, js = c.request("GET", "/api/status")
    if st != 200 or not isinstance(js, dict):
        return False
    st2, j2 = c.request("GET", "/api/jobs?status=queued&limit=5")
    st3, j3 = c.request("GET", "/api/jobs?status=running&limit=5")
    return (st2 == 200 and st3 == 200 and not j2.get("jobs") and not j3.get("jobs"))


def quiesce(c: Client, sampler: Sampler, settle: float, label: str) -> list[dict]:
    log(f"{label}: waiting for the job queue to drain")
    wait_for(lambda: jobs_idle(c), 900, 2, "the job queue to drain")
    c.close()
    time.sleep(settle)
    sampler.phase = label
    out = []
    for _ in range(5):
        out.append(sampler.take())
        time.sleep(2)
    return out


def slope_per_min(points: list[tuple[float, float]]) -> float:
    if len(points) < 3:
        return 0.0
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den * 60.0


def med(samples, key):
    vals = [s[key] for s in samples if s.get(key) is not None]
    return statistics.median(vals) if vals else 0


def mounted_drives(sim_root: str) -> list[str]:
    out = []
    for name in os.listdir(sim_root):
        if os.path.exists(os.path.join(sim_root, name, ".mounted")):
            out.append(name)
    return out


def trim_check(db_path: str) -> dict:
    """Run the app's own trimming code against the soak database (as the 04:10 task does)."""
    code = r"""
import json, sys
sys.path.insert(0, sys.argv[2])
from config import TestConfig, config
class SoakTrim(TestConfig):
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + sys.argv[1]
    SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"timeout": 30}}
config["soaktrim"] = SoakTrim
from app import create_app, db
from app.models import Event, Job, JobLog
app = create_app("soaktrim")
with app.app_context():
    from app.services import events
    before = {"events": Event.query.count(), "job_logs": JobLog.query.count(), "jobs": Job.query.count()}
    n_ev = events.trim_events(keep=500)
    trim_logs = getattr(events, "trim_job_logs", None)
    n_jl = trim_logs(older_than_days=0) if trim_logs else None
    after = {"events": Event.query.count(), "job_logs": JobLog.query.count(), "jobs": Job.query.count()}
print(json.dumps({"before": before, "after": after, "trimmed_events": n_ev, "trimmed_job_logs": n_jl,
                  "has_job_log_trim": trim_logs is not None}))
"""
    cp = subprocess.run([sys.executable, "-c", code, db_path, ROOT], capture_output=True, text=True,
                        timeout=300, cwd=ROOT, env={k: v for k, v in os.environ.items()
                                                    if not k.startswith(("SOURCE_", "DRIVE_"))})
    try:
        return json.loads(cp.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": (cp.stderr or cp.stdout)[-2000:]}


# ── SSH readout: shutdown, restart and reload checks ─────────────────────

def ssh_banner(port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sk:
            return sk.recv(64).startswith(b"SSH-")
    except OSError:
        return False


def _port_bindable(port: int, reuse: bool) -> str:
    sk = socket.socket()
    try:
        if reuse:
            sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sk.bind(("127.0.0.1", port))
        sk.listen(1)
        return "free"
    except OSError as exc:
        return f"{type(exc).__name__}: {exc.strerror}"
    finally:
        sk.close()


class _Viewers:
    """Live viewers in a thread of this process: first frame, then read until the end."""

    def __init__(self, port: int, n: int):
        self.port, self.n = port, n
        self.ready = threading.Event()
        self.results: list[dict] = []
        self.thread = threading.Thread(target=self._run, daemon=True, name="viewers")
        self.thread.start()

    def _run(self):
        import asyncio
        sys.path.insert(0, HERE)
        import ssh_load

        async def one(i):
            r = {"first_frame": False, "goodbye": False, "ended_after_s": None, "error": None}
            self.results.append(r)
            try:
                conn = await ssh_load.connect(self.port)
                proc = await conn.create_process(term_type="xterm", term_size=(120, 34))
                await ssh_load.read_until(proc.stdout, "Quit")
                r["first_frame"] = True
                if sum(x["first_frame"] for x in self.results) == self.n:
                    self.ready.set()
                buf = ""
                t_end = None
                while True:
                    chunk = await proc.stdout.read(65536)
                    if not chunk:
                        break
                    buf = (buf + chunk)[-4000:]
                    if "stopping" in buf and t_end is None:
                        t_end = time.monotonic()
                        r["goodbye"] = True
                r["ended_at"] = time.monotonic()
                conn.close()
            except Exception as exc:  # noqa: BLE001
                r["error"] = f"{type(exc).__name__}: {exc}"
                r["ended_at"] = time.monotonic()
                self.ready.set()

        async def main_():
            await asyncio.gather(*(one(i) for i in range(self.n)))

        asyncio.run(main_())


def restart_checks(gun, gun_cmd, env, base, port, ssh_port, report, failures):
    """SIGTERM gunicorn's master (as systemd does, KillMode=mixed) with viewers connected,
    one of them stopped (SIGSTOP) and one connection mid-handshake; start it again at
    once; then SIGHUP (gunicorn reload: the new worker starts before the old one stops)."""
    out: dict = {}
    script = os.path.join(HERE, "ssh_load.py")
    viewers = _Viewers(ssh_port, 3)
    stalled = subprocess.Popen([sys.executable, script, "one", str(ssh_port)])
    half = socket.create_connection(("127.0.0.1", ssh_port), timeout=5)
    viewers.ready.wait(30)
    time.sleep(3)
    stalled.send_signal(signal.SIGSTOP)
    time.sleep(1)
    t0 = time.monotonic()
    os.kill(gun.pid, signal.SIGTERM)
    try:
        gun.wait(timeout=90)
    except subprocess.TimeoutExpired:
        os.killpg(gun.pid, signal.SIGKILL)
        gun.wait()
        failures.append("gunicorn did not stop within 90 s of SIGTERM")
    out["sigterm_exit_s"] = round(time.monotonic() - t0, 2)
    out["exit_code"] = gun.returncode
    out["port_after_exit_reuseaddr"] = _port_bindable(ssh_port, True)
    out["port_after_exit_plain"] = _port_bindable(ssh_port, False)
    viewers.thread.join(15)
    out["viewers"] = [{"first_frame": r["first_frame"], "goodbye": r["goodbye"], "error": r["error"],
                       "ended_after_sigterm_s": round(r["ended_at"] - t0, 2) if r.get("ended_at") else None}
                      for r in viewers.results]
    stalled.kill()
    stalled.send_signal(signal.SIGCONT)
    stalled.wait()
    half.close()
    if out["sigterm_exit_s"] > 15:
        failures.append(f"gunicorn took {out['sigterm_exit_s']} s to stop after SIGTERM with SSH viewers")
    if not all(v["goodbye"] for v in out["viewers"]):
        failures.append(f"not every SSH viewer got the 'stopping' line: {out['viewers']}")

    # Start again straight away: the SSH port must be taken back at once.
    t1 = time.monotonic()
    with open(os.path.join(base, "gunicorn-restart.log"), "wb") as fh:
        gun = subprocess.Popen(gun_cmd, cwd=ROOT, env=env, stdout=fh, stderr=subprocess.STDOUT,
                               start_new_session=True)
    c = Client(port)
    http_ok = wait_for(lambda: c.request("GET", "/api/status", timeout=5)[0] == 200, 60, 0.2)
    ssh_ok = wait_for(lambda: ssh_banner(ssh_port), 30, 0.2)
    out["restart"] = {"http_ok": http_ok, "ssh_ok": ssh_ok, "ssh_up_after_s": round(time.monotonic() - t1, 2)}
    if ssh_ok:
        v = _Viewers(ssh_port, 1)
        out["restart"]["frame"] = v.ready.wait(30) and v.results[0]["first_frame"]
    if not ssh_ok:
        failures.append("after a restart the SSH readout did not come back")

    # SIGHUP: gunicorn reload starts a new worker before stopping the old one. (Close our
    # keep-alive HTTP connection first: gthread drops idle keep-alive sockets of a worker
    # it stops without closing them, a ResourceWarning that has nothing to do with SSH.)
    c.close()
    kids = _children(gun.pid)
    os.kill(gun.pid, signal.SIGHUP)
    wait_for(lambda: _children(gun.pid) and set(_children(gun.pid)).isdisjoint(kids), 90, 0.5, "the HUP reload")
    time.sleep(5)
    st, js = c.request("GET", "/api/events?limit=50")
    text = json.dumps(js) if js is not None else ""
    out["hup"] = {"ssh_ok": ssh_banner(ssh_port),
                  "listen_failed_event": "TERMINAL_LISTEN_FAILED" in text,
                  "new_worker": _children(gun.pid)}
    if not out["hup"]["ssh_ok"]:
        out["hup"]["ssh_ok_after_30s"] = wait_for(lambda: ssh_banner(ssh_port), 30, 1)
    c.close()
    os.kill(gun.pid, signal.SIGTERM)
    try:
        gun.wait(timeout=90)
    except subprocess.TimeoutExpired:
        os.killpg(gun.pid, signal.SIGKILL)
        gun.wait()
    report["shutdown"] = out
    return gun


# ── Diagnostics (--diagnose): tracemalloc + object counts inside the worker ──

GUNICORN_DIAG_CONF = r"""
import os, threading, time

DIAG_DIR = {diag_dir!r}


def _native():
    # C-level memory the tracemalloc snapshot cannot see (SQLite page caches, other C
    # libraries): glibc malloc in use vs. free-but-kept.
    import ctypes, ctypes.util
    out = {{}}
    try:
        class MI2(ctypes.Structure):
            _fields_ = [(n, ctypes.c_size_t) for n in ("arena", "ordblks", "smblks", "hblks", "hblkhd",
                        "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost")]
        libc = ctypes.CDLL("libc.so.6")
        libc.mallinfo2.restype = MI2
        mi = libc.mallinfo2()
        out["malloc_in_use_kib"] = (mi.uordblks + mi.hblkhd) / 1024
        out["malloc_free_kept_kib"] = mi.fordblks / 1024
        out["malloc_arena_kib"] = mi.arena / 1024
    except Exception as exc:
        out["malloc_error"] = repr(exc)
    return out


def post_fork(server, worker):
    import gc, json, tracemalloc
    from collections import Counter
    tracemalloc.start(12)

    def loop():
        while True:
            time.sleep(0.5)
            for name in sorted(os.listdir(DIAG_DIR)):
                if not name.startswith("request-"):
                    continue
                label = name[len("request-"):]
                gc.collect()
                tracemalloc.take_snapshot().dump(os.path.join(DIAG_DIR, label + ".snap"))
                types = Counter(type(o).__qualname__ for o in gc.get_objects())
                names = sorted(t.name for t in threading.enumerate())
                with open(os.path.join(DIAG_DIR, label + ".json"), "w") as fh:
                    json.dump({{"types": types, "threads": names, "native": _native()}}, fh)
                os.remove(os.path.join(DIAG_DIR, name))

    threading.Thread(target=loop, daemon=True, name="soak-diag").start()
"""


# Experiment (--sqlite-cache-kib): cap every SQLite connection's page cache, to tell
# cache growth (bounded) from a leak. Registered in the worker before the app connects.
GUNICORN_SQLITE_CACHE_CONF = r"""

def _soak_cache_listener():
    from sqlalchemy import event as sa_event
    from sqlalchemy.engine import Engine

    @sa_event.listens_for(Engine, "connect")
    def _small_cache(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA cache_size=-{kib}")
        cur.close()


_soak_cache_listener()
"""


def diag_snapshot(diag_dir: str, label: str) -> None:
    open(os.path.join(diag_dir, "request-" + label), "w").close()
    wait_for(lambda: not os.path.exists(os.path.join(diag_dir, "request-" + label)), 120, 0.5,
             f"diagnostic snapshot {label}")


def diag_compare(diag_dir: str, a: str, b: str, top: int = 15) -> dict:
    import tracemalloc
    s1 = tracemalloc.Snapshot.load(os.path.join(diag_dir, a + ".snap"))
    s2 = tracemalloc.Snapshot.load(os.path.join(diag_dir, b + ".snap"))
    out = {"total_kib": [sum(x.size for x in s1.statistics("filename")) / 1024,
                         sum(x.size for x in s2.statistics("filename")) / 1024]}
    out["by_line"] = [f"{st.size_diff / 1024:+.1f} KiB {st.count_diff:+d} objs  {st.traceback[0]}"
                      for st in s2.compare_to(s1, "lineno")[:top]]
    out["by_traceback"] = []
    for st in s2.compare_to(s1, "traceback")[:5]:
        frames = [str(f) for f in st.traceback if "/321Backup/app/" in f.filename][:4]
        out["by_traceback"].append(f"{st.size_diff / 1024:+.1f} KiB {st.count_diff:+d}: "
                                   + (" <- ".join(frames) or str(st.traceback[0])))
    with open(os.path.join(diag_dir, a + ".json")) as fh:
        j1 = json.load(fh)
    with open(os.path.join(diag_dir, b + ".json")) as fh:
        j2 = json.load(fh)
    diffs = Counter(j2["types"])
    diffs.subtract(j1["types"])
    out["object_types"] = [f"{k}: {v:+d}" for k, v in diffs.most_common(top) if v > 0]
    out["threads"] = {"start": j1["threads"], "end": j2["threads"]}
    out["native"] = {"start": j1.get("native"), "end": j2.get("native")}
    return out


# ── Main ─────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--minutes", type=float, default=float(os.environ.get("SOAK_MINUTES", 10)),
                    help="loaded run time (default 10)")
    ap.add_argument("--warmup", type=float, default=None,
                    help="seconds of load ignored for the slope (default 20%% of the run, at least 90)")
    ap.add_argument("--sample", type=float, default=3.0, help="seconds between samples (default 3)")
    ap.add_argument("--threads", type=int, default=4, help="gunicorn --threads (default 4)")
    ap.add_argument("--hammer", type=int, default=3, help="flat-out polling threads (default 3)")
    ap.add_argument("--tabs", type=int, default=3, help="dashboard tabs polling at UI rate (default 3)")
    ap.add_argument("--nights", type=int, default=4, help="source nights at the start (default 4)")
    ap.add_argument("--seed", type=int, default=321)
    ap.add_argument("--keep-extra-nights", type=int, default=2,
                    help="older nights the load adds are deleted again beyond this many (default 2; "
                         "0 = keep every one, so the data set grows during the run)")
    ap.add_argument("--sqlite-cache-kib", type=int, default=0,
                    help="experiment: cap each SQLite connection's page cache (0 = app default, 2 MiB)")
    ap.add_argument("--malloc-arena-max", type=int, default=0,
                    help="set MALLOC_ARENA_MAX for the worker (glibc; 0 = leave unset)")
    ap.add_argument("--only", default="",
                    help="run only these load parts (comma list of: " + ", ".join(Load.PARTS) + "); "
                         "for finding which part leaks")
    ap.add_argument("--keep", action="store_true", help="keep the temp folder (logs, DB, samples)")
    ap.add_argument("--diagnose", action="store_true",
                    help="run tracemalloc in the worker and report what grew between the idle points "
                         "(slower, uses more memory: do not judge RSS from such a run)")
    ap.add_argument("--max-rss-slope", type=float, default=0.5, help="MiB/min after warm-up (default 0.5)")
    ap.add_argument("--max-rss-growth", type=float, default=12.0,
                    help="MiB, loaded median first vs last window (default 12)")
    ap.add_argument("--max-fd-growth", type=int, default=2, help="idle fds end vs start (default 2)")
    ap.add_argument("--max-thread-growth", type=int, default=2, help="idle threads end vs start (default 2)")
    ap.add_argument("--ssh-sessions", type=int, default=4,
                    help="status readout viewers kept connected (default 4; 0 = readout off, "
                         "TERMINAL_SSH_PORT=0, for a baseline without it)")
    ap.add_argument("--ssh-churn", type=int, default=3,
                    help="workers connecting and disconnecting viewers in every way (default 3)")
    ap.add_argument("--ssh-refresh", type=int, default=1, help="TERMINAL_REFRESH_SECONDS (default 1)")
    ap.add_argument("--no-restart-check", action="store_true",
                    help="skip the SIGTERM-with-viewers / restart / SIGHUP checks at the end")
    args = ap.parse_args(argv)
    global SSH_PORT
    parts = tuple(x.strip() for x in args.only.split(",")) if args.only else Load.PARTS
    unknown = set(parts) - set(Load.PARTS)
    if unknown:
        ap.error(f"--only: unknown part(s) {', '.join(sorted(unknown))}; choose from {', '.join(Load.PARTS)}")

    if not os.path.exists(os.path.join(PG_BIN, "pg_ctl")):
        print(f"PostgreSQL binaries not found in {PG_BIN} (set TEST_PG_BIN)", file=sys.stderr)
        return 2
    rng = random.Random(args.seed)
    base = tempfile.mkdtemp(prefix="321b-soak-")
    os.chmod(base, 0o755)
    log(f"work folder {base}")
    world = None
    gun = None
    kuma_srv = None
    sink = None
    failures: list[str] = []
    try:
        world = World(base, args.nights)
        log(f"night size {world.night_bytes / MiB:.2f} MiB, drive size {world.drive_bytes / MiB:.1f} MiB")

        kuma_srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _KumaHandler)
        kuma_srv.daemon_threads = True
        threading.Thread(target=kuma_srv.serve_forever, daemon=True).start()
        sink = SyslogSink()

        state = os.path.join(base, "state")
        os.makedirs(state)
        helper_conf = os.path.join(state, "helper.conf")
        open(helper_conf, "w").close()
        install_id = os.path.join(state, "install-id")
        with open(install_id, "w") as fh:
            fh.write(str(uuid.uuid4()) + "\n")
        db_path = os.path.join(state, "321backup.db")
        port = demo.free_port()
        ssh_port = 0
        if args.ssh_sessions > 0:
            while not ssh_port or ssh_port == port:
                ssh_port = demo.free_port()
        SSH_PORT = ssh_port
        p = world.paths
        env = {k: v for k, v in os.environ.items() if k not in ("FLASK_DEBUG",)}
        env.update({
            "FLASK_ENV": "production", "SECRET_KEY": secrets.token_hex(32), "ALLOW_SIM_BACKEND": "1",
            "DATABASE_URL": f"sqlite:///{db_path}", "TRUSTED_HOSTS": "127.0.0.1,localhost",
            "HELPER_CONF": helper_conf, "INSTALL_ID_FILE": install_id,
            "DRIVE_BACKEND": "sim", "SIM_DRIVE_ROOT": p["SIM_DRIVE_ROOT"], "SOURCE_ROOT": p["SOURCE_ROOT"],
            "REFRESH_LOG": p["REFRESH_LOG"], "HOLD_FLAG_PATH": p["HOLD_FLAG_PATH"], "MOUNT_ROOT": p["MOUNT_ROOT"],
            "PG_BIN_DIR": PG_BIN, "LOCAL_PG_HOST": world.pg.sock, "LOCAL_PG_PORT": str(world.pg.port),
            "LOCAL_PG_USER": world.pg.user,
            "SYSLOG_HOST": "127.0.0.1", "SYSLOG_PORT": str(sink.port),
            "KUMA_PUSH_URL": f"http://127.0.0.1:{kuma_srv.server_address[1]}/api/push/soak?status=up&msg=OK&ping=",
            # First-boot seeds (editable settings).
            "SYSLOG_ENABLED": "true", "DRIVE_POLL_SECONDS": "2", "INSERT_SETTLE_SECONDS": "3",
            "KUMA_HEARTBEAT_MINUTES": "1", "FULL_READ_VERIFY": "true", "SCRUB_INTERVAL_DAYS": "30",
            "RESTORE_JOBS": "1",
            # Status readout over SSH (TERMINAL_SSH_PORT=0 = off).
            "TERMINAL_SSH_PORT": str(ssh_port), "TERMINAL_BIND": "127.0.0.1",
            "TERMINAL_HOST_KEY": os.path.join(state, "ssh_host_key"),
            "TERMINAL_MAX_SESSIONS": str(max(8, args.ssh_sessions + args.ssh_churn + 2)),
            "TERMINAL_REFRESH_SECONDS": str(args.ssh_refresh),
            # Show every ResourceWarning in the worker's log (checked at the end).
            "PYTHONWARNINGS": "always::ResourceWarning", "PYTHONUNBUFFERED": "1",
        })
        if args.malloc_arena_max:
            env["MALLOC_ARENA_MAX"] = str(args.malloc_arena_max)
        diag_dir = os.path.join(base, "diag")
        diag_args: list[str] = []
        conf_text = ""
        if args.diagnose:
            os.makedirs(diag_dir)
            conf_text += GUNICORN_DIAG_CONF.format(diag_dir=diag_dir)
        if args.sqlite_cache_kib:
            conf_text += GUNICORN_SQLITE_CACHE_CONF.format(kib=args.sqlite_cache_kib)
        if conf_text:
            conf = os.path.join(base, "gunicorn_soak.conf.py")
            with open(conf, "w") as fh:
                fh.write(conf_text)
            diag_args = ["-c", conf]
        gun_cmd = [os.path.join(ROOT, "venv", "bin", "gunicorn"), "--workers", "1", "--worker-class", "gthread",
                   "--threads", str(args.threads), "--timeout", "300", "--graceful-timeout", "60",
                   "--bind", f"127.0.0.1:{port}", "--access-logfile", "-", *diag_args, "run:app"]
        gun_log = open(os.path.join(base, "gunicorn.log"), "wb")
        gun = subprocess.Popen(gun_cmd, cwd=ROOT, env=env, stdout=gun_log, stderr=subprocess.STDOUT,
                               start_new_session=True)
        gun_log.close()
        c = Client(port)
        if not wait_for(lambda: c.request("GET", "/api/status", timeout=5)[0] == 200, 60, 1, "gunicorn"):
            raise RuntimeError("the app did not start; see gunicorn.log")
        kids = _children(gun.pid)
        if len(kids) != 1:
            raise RuntimeError(f"expected one gunicorn worker, found {kids}")
        worker = kids[0]
        log(f"gunicorn master {gun.pid}, worker {worker}, port {port}, ssh port {ssh_port or 'off'}")
        if ssh_port and not wait_for(lambda: ssh_banner(ssh_port), 30, 0.5, "the SSH readout"):
            raise RuntimeError("the SSH readout did not start; see gunicorn.log")

        sampler = Sampler(worker, db_path, args.sample)
        sampler.take()

        # Initialize the drives through the API, like a person would.
        load = Load(port, world, rng)
        load.keep_extra = args.keep_extra_nights
        load.ssh_port, load.ssh_sessions, load.ssh_churn = ssh_port, args.ssh_sessions, args.ssh_churn
        wait_for(lambda: len([d for d in c.request("GET", "/api/devices")[1]["devices"]
                              if d.get("key") in {n.lower() for n in DRIVES}]) == len(DRIVES), 30, 1,
                 "the dock poll")
        for name in DRIVES:
            st, js = c.request("POST", "/api/devices/initialize",
                               {"device_key": name.lower(), "name": name, "confirm": name, "notes": "soak"})
            if st != 202:
                raise RuntimeError(f"initialize {name}: {st} {js}")
        wait_for(lambda: len(load._drive_states(c)) == len(DRIVES), 120, 1, "drives to register")
        load.drive_ids = {n: d["id"] for n, d in load._drive_states(c).items()}
        for did in load.drive_ids.values():
            c.request("POST", f"/api/drives/{did}/sync", {})
        sampler.start()

        # ── Warm-up: the same load, so thread pools (gunicorn, APScheduler), the SQLite
        # connection pool and caches reach their working size before the baseline. ──
        warm = args.warmup if args.warmup is not None else max(90.0, 0.2 * args.minutes * 60)
        log(f"warm-up load for {warm:.0f} s")
        sampler.phase = "warmup"
        load.start(args.hammer, args.tabs, parts)
        time.sleep(warm)
        load.finish()
        ids = load.drive_ids
        idle_start = quiesce(c, sampler, 20, "idle-start")
        if args.diagnose:
            diag_snapshot(diag_dir, "idle-start")
        log(f"idle baseline: rss {med(idle_start, 'VmRSS') / 1024:.1f} MiB, fds {med(idle_start, 'fds')}, "
            f"threads {med(idle_start, 'threads')}")
        Client.errors.clear()

        # ── Load ──
        load = Load(port, world, rng)
        load.drive_ids = ids
        load.keep_extra = args.keep_extra_nights
        load.ssh_port, load.ssh_sessions, load.ssh_churn = ssh_port, args.ssh_sessions, args.ssh_churn
        load.ssh_long_stall = args.minutes >= 4
        sampler.phase = "load"
        load_t0 = time.monotonic() - sampler.t0
        load.start(args.hammer, args.tabs, parts)
        end = time.monotonic() + args.minutes * 60
        while time.monotonic() < end:
            time.sleep(min(30, max(0.1, end - time.monotonic())))
            s = sampler.samples[-1]
            log(f"rss {s['VmRSS'] / 1024:.1f} MiB  fds {s['fds']} {s['fd_kinds']}  threads {s['threads']}  "
                f"children {s['children']}  db {s['db_bytes'] / MiB:.2f} MiB  events {s.get('events')}  "
                f"jobs {s.get('jobs')}  job_logs {s.get('job_logs')}  reqs {Client.stats['2xx']}  "
                f"ssh conns {s.get('ssh_conns')}  cpu {s.get('cpu_s', 0):.0f} s")
            if gun.poll() is not None or not os.path.exists(f"/proc/{worker}"):
                failures.append("the gunicorn worker died during the run")
                break
        log("stopping load")
        load.finish()
        sampler.phase = "drain"
        load_samples = [s for s in sampler.samples if s["phase"] == "load"]
        idle_end = quiesce(Client(port), sampler, 20, "idle-end")
        if args.diagnose:
            diag_snapshot(diag_dir, "idle-end")
        # Let the scheduler's thread pool and gunicorn's keep-alive connections settle.
        sampler.stop()

        # ── Analysis ──
        # Skip the first minute of the main load (jobs queued at the start, page caches).
        steady = [s for s in load_samples if s["t"] - load_t0 >= min(60.0, args.minutes * 60 / 4)]
        report: dict = {"minutes": args.minutes, "samples": len(sampler.samples), "warmup_s": warm,
                        "steady_from_s": round(steady[0]["t"] - load_t0) if steady else None,
                        "requests": dict(Client.stats), "load_counts": dict(load.counts),
                        "kuma_pushes": dict(_KumaHandler.hits),
                        "syslog": {"udp": sink.udp_msgs, "tcp": sink.tcp_msgs, "tcp_connections": sink.tcp_conns,
                                   "tcp_open_now": sink.tcp_open}}
        report["ssh"] = {"port": ssh_port, "results": load.ssh_results}
        cpu = [(s["t"], s["cpu_s"]) for s in steady if "cpu_s" in s]
        report["cpu_s_per_min_under_load"] = slope_per_min(cpu)
        first = sampler.samples[0]
        if ssh_port:
            report["ssh"].update({
                "conns_max_load": max((s.get("ssh_conns", 0) for s in load_samples), default=0),
                "conns_idle_start": idle_start[-1].get("ssh_conns"), "conns_idle_end": idle_end[-1].get("ssh_conns"),
                "listening_idle_end": idle_end[-1].get("ssh_listen")})
            if idle_end[-1].get("ssh_conns"):
                failures.append(f"{idle_end[-1]['ssh_conns']} SSH connection(s) still open in the worker when idle")
            if idle_end[-1].get("ssh_listen") != 1:
                failures.append("the SSH readout is not listening at the end of the run")
            for res in load.ssh_results:
                c_ = res.get("counts", {})
                if res.get("mode") == "hold" and c_.get("hold_silent_period"):
                    failures.append(f"a live viewer got no screen update for a whole period "
                                    f"({c_['hold_silent_period']} times)")
                unexpected = {k: v for k, v in c_.items() if k.startswith("error_")}
                if unexpected:
                    failures.append(f"SSH {res.get('mode')} errors: {unexpected}; first: {res.get('errors', [])[:3]}")
        report["process"] = {
            "rss_mib": {"first": first["VmRSS"] / 1024, "idle_start": med(idle_start, "VmRSS") / 1024,
                        "idle_end": med(idle_end, "VmRSS") / 1024, "peak": max(s["VmHWM"] for s in sampler.samples) / 1024},
            "fds": {"first": first["fds"], "idle_start": med(idle_start, "fds"), "idle_end": med(idle_end, "fds"),
                    "max_load": max((s["fds"] for s in load_samples), default=0),
                    "idle_start_kinds": idle_start[-1]["fd_kinds"], "idle_end_kinds": idle_end[-1]["fd_kinds"],
                    "idle_end_files": sorted(t for t in idle_end[-1]["fd_targets"] if t.startswith("/"))},
            "threads": {"first": first["threads"], "idle_start": med(idle_start, "threads"),
                        "idle_end": med(idle_end, "threads"),
                        "max_load": max((s["threads"] for s in load_samples), default=0)},
            "children_idle_end": idle_end[-1]["child_comms"],
        }
        if len(steady) >= 6:
            w = max(3, len(steady) // 5)
            rss_first, rss_last = med(steady[:w], "VmRSS") / 1024, med(steady[-w:], "VmRSS") / 1024
            rss_slope = slope_per_min([(s["t"], s["VmRSS"] / 1024) for s in steady])
            fd_slope = slope_per_min([(s["t"], s["fds"]) for s in steady])
            th_slope = slope_per_min([(s["t"], s["threads"]) for s in steady])
            report["steady"] = {"samples": len(steady), "rss_first_window_mib": rss_first,
                                "rss_last_window_mib": rss_last, "rss_slope_mib_per_min": rss_slope,
                                "fd_slope_per_min": fd_slope, "thread_slope_per_min": th_slope,
                                "fd_first_window": med(steady[:w], "fds"), "fd_last_window": med(steady[-w:], "fds"),
                                "thread_first_window": med(steady[:w], "threads"),
                                "thread_last_window": med(steady[-w:], "threads")}
            if rss_slope > args.max_rss_slope and rss_last - rss_first > args.max_rss_growth:
                failures.append(f"RSS keeps growing: {rss_slope:.2f} MiB/min after warm-up "
                                f"({rss_first:.1f} -> {rss_last:.1f} MiB)")
            if fd_slope > 0.5 and med(steady[-w:], "fds") - med(steady[:w], "fds") > args.max_fd_growth:
                failures.append(f"open file descriptors keep growing under load: {fd_slope:.2f}/min")
        else:
            failures.append("too few samples after warm-up for a slope; run longer")
        dfd = med(idle_end, "fds") - med(idle_start, "fds")
        if dfd > args.max_fd_growth:
            new_fds = sorted(set(idle_end[-1]["fd_targets"]) - set(idle_start[-1]["fd_targets"]))
            failures.append(f"idle open fds grew by {dfd}: new {new_fds}")
        dth = med(idle_end, "threads") - med(idle_start, "threads")
        if dth > args.max_thread_growth:
            failures.append(f"idle thread count grew by {dth} (leaked threading.Timer or worker threads?)")
        zombies_seen = Counter()
        for s in sampler.samples:
            for z in s["zombies"]:
                zombies_seen[z] += 1
        persistent = [z for z, n in zombies_seen.items() if n >= 3]
        report["zombies"] = {"seen": len(zombies_seen), "persistent": persistent,
                             "idle_end": idle_end[-1]["zombies"]}
        if persistent or idle_end[-1]["zombies"]:
            failures.append(f"zombie child processes: {persistent or idle_end[-1]['zombies']}")
        if idle_end[-1]["children"]:
            failures.append(f"child processes still running when idle: {idle_end[-1]['child_comms']}")
        left = mounted_drives(world.sim_root)
        report["mounted_when_idle"] = left
        if left:
            failures.append(f"drives left mounted when idle: {left}")
        if sink.tcp_open > 1:
            failures.append(f"{sink.tcp_open} syslog TCP connections still open (one expected at most)")
        errors_5xx = [e for e in Client.errors if " -> 0 " not in e]
        report["http_errors"] = Client.errors[:20]
        if errors_5xx:
            failures.append(f"{len(errors_5xx)} server error(s) (5xx); first: {errors_5xx[0]}")
        if load.counts.get("load_thread_crash"):
            failures.append("a load thread crashed (see above)")

        # DB growth.
        ev = [s.get("events") or 0 for s in load_samples]
        jl = [s.get("job_logs") or 0 for s in load_samples]
        dur_min = max(1e-9, (load_samples[-1]["t"] - load_samples[0]["t"]) / 60) if load_samples else 1
        report["db"] = {"db_mib_first": first["db_bytes"] / MiB, "db_mib_end": idle_end[-1]["db_bytes"] / MiB,
                        "events_end": idle_end[-1].get("events"), "jobs_end": idle_end[-1].get("jobs"),
                        "job_logs_end": idle_end[-1].get("job_logs"),
                        "events_per_min": (ev[-1] - ev[0]) / dur_min if ev else 0,
                        "job_logs_per_min": (jl[-1] - jl[0]) / dur_min if jl else 0}

        # Stop the server (graceful, like systemctl stop) and look at its log.
        if ssh_port and not args.no_restart_check:
            gun = restart_checks(gun, gun_cmd, env, base, port, ssh_port, report, failures)
        else:
            os.killpg(gun.pid, signal.SIGTERM)
            try:
                gun.wait(timeout=90)
            except subprocess.TimeoutExpired:
                os.killpg(gun.pid, signal.SIGKILL)
                gun.wait()
                failures.append("gunicorn did not stop within 90 s of SIGTERM")
        text = ""
        for name in sorted(os.listdir(base)):
            if name.startswith("gunicorn") and name.endswith(".log"):
                with open(os.path.join(base, name), encoding="utf-8", errors="replace") as fh:
                    text += fh.read()
        rw = [ln for ln in text.splitlines() if "ResourceWarning" in ln]
        tb = text.count("Traceback (most recent call last)")
        report["log"] = {"resource_warnings": len(rw), "resource_warning_lines": rw[:10], "tracebacks": tb,
                         "errors": [ln for ln in text.splitlines() if " ERROR " in ln][:15]}
        if rw:
            failures.append(f"{len(rw)} ResourceWarning(s) in the worker log; first: {rw[0]}")

        if args.diagnose:
            try:
                report["diagnose"] = diag_compare(diag_dir, "idle-start", "idle-end")
            except Exception as exc:
                report["diagnose"] = {"error": f"{type(exc).__name__}: {exc}"}
        report["trim"] = trim_check(db_path)
        tr = report["trim"]
        if "error" in tr:
            failures.append("trim check failed: " + tr["error"][-300:])
        else:
            if tr["after"]["events"] > 500:
                failures.append(f"events not trimmed: {tr['after']['events']} rows left (keep=500)")
            if not tr.get("has_job_log_trim"):
                failures.append("job_logs is never trimmed (no events.trim_job_logs)")

        with open(os.path.join(base, "samples.json"), "w") as fh:
            json.dump([{k: v for k, v in x.items() if k != "fd_targets"} for x in sampler.samples], fh)
        report["failures"] = failures
        print(json.dumps(report, indent=2, default=str))
        log("PASS: no leak found" if not failures else "FAIL:\n  - " + "\n  - ".join(failures))
        return 1 if failures else 0
    except Exception:
        traceback.print_exc()
        return 1
    finally:
        if gun is not None and gun.poll() is None:
            try:
                os.killpg(gun.pid, signal.SIGKILL)
            except OSError:
                pass
            gun.wait()
        if kuma_srv is not None:
            kuma_srv.shutdown()
            kuma_srv.server_close()
        if sink is not None:
            sink.close()
        if world is not None:
            world.stop()
        if args.keep:
            log(f"kept {base}")
        else:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
