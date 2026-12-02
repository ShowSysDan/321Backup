"""
Thin, safe wrappers around the PostgreSQL client programs.

Dump inspection (no server needed):
  * ``toc``              — ``pg_restore -l``: archive header + every TOC entry
  * ``full_read``        — ``pg_restore -f /dev/null``: decompress every byte of a dump
  * ``export_table_csv`` — ``pg_restore -a -n <schema> -t <table> -f -``: stream one
                           table's COPY data out of a dump as CSV
  * ``check_globals``    — sanity check of a ``pg_dumpall -g`` file

Local cluster (headset's own PostgreSQL, *never* production):
  * ``psql_conn_args``, ``run_sql``, ``exec_sql``, ``list_databases``

Rules: argv lists only (never a shell), no secrets on argv (local socket +
peer auth by default; a password, if ever needed, belongs in ~/.pgpass of the
service user), identifiers are always quoted by the caller or by psql's
``:"var"`` interpolation, and every failure raises ``PgToolError`` carrying the
tool's stderr.

Binaries come from the ``PG_BIN_DIR`` setting (headset: /usr/lib/postgresql/17/bin)
with a fallback to ``PATH``. pg_restore must be at least as new as the pg_dump
that wrote the archive.
"""
from __future__ import annotations

import codecs
import csv
import io
import os
import re
import shutil
import subprocess
import threading
import time
from collections import Counter, deque
from typing import Callable, Iterator

PSQL_FIELD_SEP = "\x1f"     # ASCII unit separator between columns
_NULL_SENTINEL = "\x01\x02NULL\x02\x01"
_TOOL_RE = re.compile(r"^[a-z_]+$")
_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_STDERR_KEEP = 64 * 1024
CSV_CHUNK = 256 * 1024


class PgToolError(Exception):
    """A PostgreSQL client program failed; ``str(exc)`` is a readable reason (stderr)."""


# ── Binaries / environment ───────────────────────────────────────────────

def _cfg(app, key, default=None):
    if app is None:
        try:
            from flask import current_app
            app = current_app._get_current_object()
        except Exception:
            return default
    return app.config.get(key, default)


def bin(app, name: str) -> str:  # noqa: A001 - name fixed by the module contract
    """Absolute path of a PostgreSQL client program: PG_BIN_DIR/<name> if executable,
    else the first match on PATH. Raises PgToolError if neither exists."""
    if not _TOOL_RE.match(name or ""):
        raise PgToolError(f"invalid tool name {name!r}")
    bin_dir = (_cfg(app, "PG_BIN_DIR") or "").strip()
    if bin_dir:
        cand = os.path.join(bin_dir, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            _check_trusted(cand)
            return cand
    found = shutil.which(name)
    if found:
        _check_trusted(found)
        return found
    raise PgToolError(f"{name} not found in PG_BIN_DIR ({bin_dir or 'unset'}) or PATH")


def _check_trusted(path: str) -> None:
    """A PostgreSQL program is only run when it and its folder are owned by root (or the
    service user itself) and nobody else can write to them: anyone able to replace
    pg_restore would otherwise run code as the service user."""
    me = os.geteuid()
    for p in (os.path.realpath(path), os.path.dirname(os.path.realpath(path))):
        try:
            st = os.stat(p)
        except OSError as exc:
            raise PgToolError(f"cannot check {p}: {exc}") from exc
        if st.st_uid not in (0, me) or st.st_mode & 0o022:
            raise PgToolError(f"refusing to run {path}: {p} is writable by other users or not owned "
                              "by root (fix its ownership/permissions, or point PG_BIN_DIR elsewhere in .env)")


def _env() -> dict:
    env = dict(os.environ)
    env.setdefault("PGCONNECT_TIMEOUT", "10")
    env["PGAPPNAME"] = "321backup"
    env["LC_MESSAGES"] = "C"
    return env


def _tail(text: str, limit: int = 2000) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "…" + text[-limit:]


class _StderrReader(threading.Thread):
    """Drains a process's stderr in the background (prevents pipe deadlock) and keeps the tail."""

    def __init__(self, stream, line_cb: Callable[[str], None] | None = None):
        super().__init__(daemon=True)
        self._stream = stream
        self._line_cb = line_cb
        self._buf: deque[str] = deque()
        self._size = 0

    def run(self):
        try:
            for raw in iter(self._stream.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip("\n")
                self._buf.append(line)
                self._size += len(line) + 1
                while self._size > _STDERR_KEEP and len(self._buf) > 1:
                    self._size -= len(self._buf.popleft()) + 1
                if self._line_cb:
                    try:
                        self._line_cb(line)
                    except Exception:
                        pass
        except (OSError, ValueError):
            pass

    @property
    def text(self) -> str:
        return "\n".join(self._buf)


def _stop(proc: subprocess.Popen, grace: float = 5.0) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    except OSError:
        pass


def _run_capture(argv: list[str], *, input_bytes: bytes | None = None, timeout: float | None = None,
                 what: str = "") -> bytes:
    """Run to completion; return stdout bytes; PgToolError on failure (stderr in message)."""
    try:
        cp = subprocess.run(argv, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=None if input_bytes is not None else subprocess.DEVNULL,
                            env=_env(), timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise PgToolError(f"{what or os.path.basename(argv[0])} timed out after {timeout:.0f}s") from exc
    except OSError as exc:
        raise PgToolError(f"cannot run {argv[0]}: {exc}") from exc
    if cp.returncode != 0:
        msg = _tail(cp.stderr.decode("utf-8", "replace")) or f"exit status {cp.returncode}"
        raise PgToolError(f"{what + ': ' if what else ''}{msg}")
    return cp.stdout


def _check_dump(dump_path: str) -> None:
    if not os.path.isfile(dump_path):
        raise PgToolError(f"dump not found: {dump_path}")


# ── TOC ──────────────────────────────────────────────────────────────────

# Longest first so "MATERIALIZED VIEW DATA" wins over "MATERIALIZED VIEW".
_MULTIWORD_TYPES = sorted([
    "TABLE DATA", "TABLE ATTACH", "SEQUENCE SET", "SEQUENCE OWNED BY", "FK CONSTRAINT",
    "CHECK CONSTRAINT", "DEFAULT ACL", "MATERIALIZED VIEW", "MATERIALIZED VIEW DATA",
    "INDEX ATTACH", "FOREIGN TABLE", "FOREIGN DATA WRAPPER", "FOREIGN SERVER", "USER MAPPING",
    "LARGE OBJECT", "BLOB METADATA", "BLOB DATA", "ROW SECURITY", "EVENT TRIGGER",
    "TEXT SEARCH CONFIGURATION", "TEXT SEARCH DICTIONARY", "TEXT SEARCH PARSER",
    "TEXT SEARCH TEMPLATE", "OPERATOR CLASS", "OPERATOR FAMILY", "ACCESS METHOD",
    "PROCEDURAL LANGUAGE", "SHELL TYPE", "DATABASE PROPERTIES", "PUBLICATION TABLE",
    "PUBLICATION TABLES IN SCHEMA", "SUBSCRIPTION TABLE", "STATISTICS DATA",
    "EXTENDED STATISTICS", "DUMMY TYPE", "PENDING CONSTRAINT",
], key=len, reverse=True)

_HEADER_KEYS = {
    "dbname": "dbname",
    "toc entries": "toc_entries",
    "compression": "compression",
    "dump version": "dump_version",
    "format": "format",
    "dumped from database version": "server_version",
    "dumped by pg_dump version": "pg_dump_version",
}
_ENTRY_RE = re.compile(r"^(\d+);\s+(\d+)\s+(\d+)\s+(.*)$")
_CREATED_RE = re.compile(r"^;\s*Archive created at (.+?)\s*$")
_HDR_RE = re.compile(r"^;\s+([A-Za-z][A-Za-z_ ]*?):\s*(.*?)\s*$")


def _split_type(rest: str) -> tuple[str, str]:
    for t in _MULTIWORD_TYPES:
        if rest.startswith(t + " ") or rest == t:
            return t, rest[len(t) + 1:]
    head, _, tail = rest.partition(" ")
    return head, tail


def _split_schema(rest: str, known_schemas: set[str]) -> tuple[str, str]:
    """``rest`` is '<schema> <name>' where both may contain spaces; prefer the longest known schema."""
    best = None
    for s in known_schemas:
        if rest.startswith(s + " ") or rest == s:
            if best is None or len(s) > len(best):
                best = s
    if best is not None:
        return best, rest[len(best) + 1:]
    head, _, tail = rest.partition(" ")
    return head, tail


def parse_toc(text: str) -> dict:
    """Parse ``pg_restore -l`` output (see ``toc``). Pure function, exposed for tests."""
    header = {"archive_created": None, "dbname": None, "toc_entries": None, "compression": None,
              "dump_version": None, "format": None, "server_version": None, "pg_dump_version": None}
    raw_entries: list[tuple[int, str, str, str]] = []  # id, type, "schema name", owner
    for line in text.splitlines():
        if line.startswith(";"):
            m = _CREATED_RE.match(line)
            if m:
                header["archive_created"] = m.group(1)
                continue
            m = _HDR_RE.match(line)
            if m:
                key = _HEADER_KEYS.get(m.group(1).strip().lower())
                if key:
                    val = m.group(2)
                    header[key] = int(val) if key == "toc_entries" and val.isdigit() else val
            continue
        m = _ENTRY_RE.match(line)
        if not m:
            continue
        etype, rest = _split_type(m.group(4))
        # Owner is the last space-separated token; an empty owner leaves a trailing space.
        body, sep, owner = rest.rpartition(" ")
        if not sep:
            body, owner = rest, ""
        raw_entries.append((int(m.group(1)), etype, body, owner))

    known = {"-", "public", "pg_catalog"}
    for _id, etype, body, _owner in raw_entries:
        if etype == "SCHEMA" and body.startswith("- "):
            known.add(body[2:])

    entries = []
    for eid, etype, body, owner in raw_entries:
        schema, name = _split_schema(body, known)
        entries.append({"id": eid, "type": etype, "schema": schema, "name": name, "owner": owner})
    counts = dict(Counter(e["type"] for e in entries))
    return {"header": header, "entries": entries, "counts": counts}


def toc(app, dump_path: str) -> dict:
    """``pg_restore -l`` → {"header": {...}, "entries": [{id,type,schema,name,owner}], "counts": {type: n}}.
    ``schema`` is "-" for objects without one. Raises PgToolError on failure."""
    _check_dump(dump_path)
    out = _run_capture([bin(app, "pg_restore"), "-l", dump_path], timeout=1800,
                       what=f"pg_restore -l {os.path.basename(dump_path)}")
    result = parse_toc(out.decode("utf-8", "replace"))
    if not result["header"]["format"] and not result["entries"]:
        raise PgToolError(f"pg_restore -l produced no TOC for {os.path.basename(dump_path)}")
    return result


def toc_summary(t: dict) -> dict:
    """Compact per-dump facts kept in catalogs/manifests: header fields + table_count."""
    out = dict(t.get("header") or {})
    out["table_count"] = int((t.get("counts") or {}).get("TABLE", 0))
    out["table_data_count"] = int((t.get("counts") or {}).get("TABLE DATA", 0))
    return out


def data_tables(t: dict) -> list[tuple[str, str]]:
    """(schema, table) of every TABLE DATA entry, in TOC order."""
    return [(e["schema"], e["name"]) for e in t.get("entries", []) if e["type"] == "TABLE DATA"]


# ── Full read ────────────────────────────────────────────────────────────

def full_read(app, dump_path: str, cancel_cb: Callable[[], None] | None = None,
              stderr_cb: Callable[[str], None] | None = None, poll_seconds: float = 1.0) -> None:
    """Decompress the whole archive with ``pg_restore -f /dev/null``. stderr is streamed
    (``stderr_cb(line)``) and ``cancel_cb()`` is polled; if it raises, pg_restore is
    terminated and the exception propagates. Raises PgToolError on non-zero exit."""
    _check_dump(dump_path)
    argv = [bin(app, "pg_restore"), "-f", os.devnull, dump_path]
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, env=_env())
    except OSError as exc:
        raise PgToolError(f"cannot run pg_restore: {exc}") from exc
    reader = _StderrReader(proc.stderr, stderr_cb)
    reader.start()
    try:
        while True:
            try:
                rc = proc.wait(timeout=poll_seconds)
                break
            except subprocess.TimeoutExpired:
                if cancel_cb:
                    cancel_cb()
    except BaseException:
        _stop(proc)
        raise
    finally:
        reader.join(timeout=5)
        if proc.stderr:
            proc.stderr.close()
    if rc != 0:
        raise PgToolError(f"full read of {os.path.basename(dump_path)} failed: "
                          f"{_tail(reader.text) or f'exit status {rc}'}")


# ── CSV export ───────────────────────────────────────────────────────────

_COPY_ESC_RE = re.compile(rb"\\(?:([0-7]{1,3})|x([0-9A-Fa-f]{1,2})|(.))", re.DOTALL)
_SIMPLE_ESC = {b"b": b"\x08", b"f": b"\x0c", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"v": b"\x0b"}
_ENC_RE = re.compile(rb"^SET client_encoding = '([^']+)';")

# PostgreSQL encoding name → Python codec (only where the names differ).
_PG_CODECS = {
    "UTF8": "utf-8", "SQL_ASCII": "latin-1", "LATIN1": "latin-1", "LATIN2": "iso8859-2",
    "LATIN9": "iso8859-15", "WIN1252": "cp1252", "WIN1251": "cp1251", "WIN1250": "cp1250",
    "EUC_JP": "euc_jp", "SJIS": "shift_jis", "EUC_KR": "euc_kr", "BIG5": "big5", "GBK": "gbk",
    "KOI8R": "koi8_r", "KOI8U": "koi8_u", "UHC": "cp949", "GB18030": "gb18030",
}


def _copy_unescape_match(m: re.Match) -> bytes:
    if m.group(1) is not None:
        return bytes([int(m.group(1), 8) & 0xFF])
    if m.group(2) is not None:
        return bytes([int(m.group(2), 16)])
    c = m.group(3)
    return _SIMPLE_ESC.get(c, c)


def decode_copy_field(raw: bytes) -> bytes | None:
    """One field of COPY text format → raw bytes (None for ``\\N``)."""
    if raw == b"\\N":
        return None
    if b"\\" not in raw:
        return raw
    return _COPY_ESC_RE.sub(_copy_unescape_match, raw)


def decode_copy_line(line: bytes) -> list[bytes | None]:
    """One COPY text-format row (without its newline) → list of decoded fields."""
    return [decode_copy_field(f) for f in line.split(b"\t")]


def _parse_ident(s: str, i: int) -> tuple[str, int]:
    """Parse one SQL identifier at s[i:] (quoted or bare). Returns (name, next index)."""
    if i < len(s) and s[i] == '"':
        j, out = i + 1, []
        while j < len(s):
            if s[j] == '"':
                if j + 1 < len(s) and s[j + 1] == '"':
                    out.append('"')
                    j += 2
                    continue
                return "".join(out), j + 1
            out.append(s[j])
            j += 1
        raise ValueError("unterminated quoted identifier")
    j = i
    while j < len(s) and s[j] not in ' .,()"\t':
        j += 1
    if j == i:
        raise ValueError(f"identifier expected at {i}")
    return s[i:j], j


def parse_copy_header(line: str) -> tuple[str, str, list[str]]:
    """``COPY schema.table (c1, "c 2") FROM stdin;`` → (schema, table, [columns])."""
    if not line.startswith("COPY "):
        raise ValueError("not a COPY statement")
    i = 5
    first, i = _parse_ident(line, i)
    schema, table = "", first
    if i < len(line) and line[i] == ".":
        schema, (table, i) = first, _parse_ident(line, i + 1)
    while i < len(line) and line[i] == " ":
        i += 1
    cols: list[str] = []
    if i < len(line) and line[i] == "(":
        i += 1
        while True:
            while i < len(line) and line[i] == " ":
                i += 1
            if i < len(line) and line[i] == ")":
                i += 1
                break
            name, i = _parse_ident(line, i)
            cols.append(name)
            while i < len(line) and line[i] == " ":
                i += 1
            if i < len(line) and line[i] == ",":
                i += 1
            elif i < len(line) and line[i] == ")":
                i += 1
                break
            else:
                raise ValueError("bad column list")
    if not line[i:].strip().startswith("FROM stdin"):
        raise ValueError("COPY ... FROM stdin expected")
    return schema, table, cols


def export_table_csv(app, dump_path: str, schema: str, table: str) -> Iterator[bytes]:
    """Stream one table's data out of a custom-format dump as UTF-8 CSV bytes.

    Header row = column names; NULL is written as an empty unquoted field and every
    non-NULL value is quoted (so '' and NULL stay distinguishable, like PostgreSQL CSV).
    bytea values appear in PostgreSQL's hex text form (``\\x...``).

    This is a generator: pg_restore starts on the first ``next()``. If the table has no
    data entry, PgToolError is raised before anything is yielded, so a route can prime
    the generator (call ``next()`` once) before sending the response. If the consumer
    stops early (client disconnect → ``close()``), pg_restore is terminated."""
    _check_dump(dump_path)
    if not schema or not table or "\x00" in schema + table:
        raise PgToolError("schema and table are required")
    argv = [bin(app, "pg_restore"), "-a", "-n", schema, "-t", table, "-f", "-", dump_path]
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=_env(), bufsize=1024 * 1024)
    except OSError as exc:
        raise PgToolError(f"cannot run pg_restore: {exc}") from exc
    reader = _StderrReader(proc.stderr)
    reader.start()
    finished = False
    try:
        out = proc.stdout
        codec = "utf-8"
        header: list[str] | None = None
        for raw in out:
            m = _ENC_RE.match(raw)
            if m:
                name = m.group(1).decode("ascii", "replace").upper()
                codec = _PG_CODECS.get(name, name.lower())
                try:
                    codecs.lookup(codec)
                except LookupError:
                    codec = "utf-8"
                continue
            if raw.startswith(b"COPY "):
                line = raw.rstrip(b"\r\n").decode(codec, "replace")
                try:
                    _s, _t, header = parse_copy_header(line)
                except ValueError as exc:
                    raise PgToolError(f"unexpected COPY header from pg_restore: {exc}") from exc
                break
        if header is None:
            rc = proc.wait()
            reason = _tail(reader.text) if rc else ""
            raise PgToolError(reason or f"no table data for {schema}.{table} in "
                                        f"{os.path.basename(dump_path)}")

        buf = io.StringIO()
        quoting = getattr(csv, "QUOTE_NOTNULL", csv.QUOTE_MINIMAL)
        writer = csv.writer(buf, quoting=quoting, lineterminator="\r\n")
        writer.writerow(header)
        ended = False
        for raw in out:
            line = raw[:-1] if raw.endswith(b"\n") else raw
            if line == b"\\.":
                ended = True
                break
            row = [None if f is None else f.decode(codec, "replace") for f in decode_copy_line(line)]
            writer.writerow(row)
            if buf.tell() >= CSV_CHUNK:
                yield buf.getvalue().encode("utf-8")
                buf.seek(0)
                buf.truncate()
        if buf.tell():
            yield buf.getvalue().encode("utf-8")
        for _ in out:  # drain the trailer so pg_restore can exit cleanly
            pass
        rc = proc.wait()
        if rc != 0 or not ended:
            raise PgToolError(f"export of {schema}.{table} incomplete: "
                              f"{_tail(reader.text) or f'exit status {rc}'}")
        finished = True
    finally:
        if not finished:
            _stop(proc, grace=2)
        reader.join(timeout=5)
        for s in (proc.stdout, proc.stderr):
            try:
                s.close()
            except Exception:
                pass


# ── globals.sql ──────────────────────────────────────────────────────────

def check_globals(path: str) -> list[str]:
    """Problems with a pg_dumpall -g file ([] = looks sane): missing, empty, no CREATE ROLE."""
    name = os.path.basename(path)
    try:
        size = os.path.getsize(path)
    except OSError:
        return [f"{name} missing"]
    if size == 0:
        return [f"{name} is empty"]
    needle = b"CREATE ROLE"
    tail = b""
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                if needle in tail + chunk:
                    return []
                tail = chunk[-(len(needle) - 1):]
    except OSError as exc:
        return [f"{name} unreadable: {exc.strerror or exc}"]
    return [f"{name} has no CREATE ROLE statement"]


# ── Local cluster (psql) ─────────────────────────────────────────────────

def psql_conn_args(app) -> list[str]:
    """-h/-p/-U from LOCAL_PG_*; empty host → Unix socket (omit -h). Never a password.
    Raises PgToolError when LOCAL_PG_HOST names anything but the local cluster."""
    args: list[str] = []
    host = str(_cfg(app, "LOCAL_PG_HOST", "") or "").strip()
    from app.services.settings_service import local_pg_host_ok
    if not local_pg_host_ok(host):
        # Restores DROP DATABASE: never point them at another server, whatever the config says.
        raise PgToolError(f"LOCAL_PG_HOST {host!r} is not local (socket directory or localhost only)")
    if host:
        args += ["-h", host]
    port = _cfg(app, "LOCAL_PG_PORT", 5432)
    if port:
        args += ["-p", str(int(port))]
    user = str(_cfg(app, "LOCAL_PG_USER", "") or "").strip()
    if user:
        args += ["-U", user]
    return args


def _psql_argv(app, dbname: str, params: dict | None, tuples: bool) -> list[str]:
    if not dbname or "\x00" in dbname:
        raise PgToolError("database name required")
    argv = [bin(app, "psql"), "-X", "-w", "-q", "-v", "ON_ERROR_STOP=1", *psql_conn_args(app),
            "-d", dbname]
    if tuples:
        argv += ["-A", "-t", "-F", PSQL_FIELD_SEP, "-0", "-P", f"null={_NULL_SENTINEL}",
                 "-P", "pager=off"]
    for k, v in (params or {}).items():
        if not _VAR_RE.match(str(k)):
            raise PgToolError(f"invalid psql variable name {k!r}")
        sv = "" if v is None else str(v)
        if "\x00" in sv:
            raise PgToolError(f"NUL byte in parameter {k!r}")
        argv += ["-v", f"{k}={sv}"]
    argv += ["-f", "-"]
    return argv


def run_sql(app, dbname: str, sql: str, params: dict | None = None,
            timeout: float | None = 3600) -> list[tuple]:
    """Run SQL in a local database and return every result row as a tuple of strings
    (None for NULL). Rows of all statements are concatenated.

    ``params`` become psql variables: reference them as ``:'name'`` (quoted literal) or
    ``:"name"`` (quoted identifier) — psql does the quoting. Values are on argv, so never
    pass secrets. Raises PgToolError (stderr) on any error."""
    out = _run_capture(_psql_argv(app, dbname, params, tuples=True),
                       input_bytes=sql.encode("utf-8"), timeout=timeout, what=f"psql {dbname}")
    text = out.decode("utf-8", "replace")
    if not text:
        return []
    records = text.split("\x00")
    if records and records[-1] in ("", "\n"):
        records.pop()
    rows = []
    for rec in records:
        rows.append(tuple(None if v == _NULL_SENTINEL else v for v in rec.split(PSQL_FIELD_SEP)))
    return rows


def exec_sql(app, dbname: str, sql: str, params: dict | None = None,
             timeout: float | None = 3600) -> None:
    """Run statements that return no rows (DDL, DROP/CREATE DATABASE...). Same params rules
    as run_sql. Note: CREATE/DROP DATABASE cannot run inside a transaction block, so send
    them as separate statements (psql autocommits each)."""
    _run_capture(_psql_argv(app, dbname, params, tuples=False),
                 input_bytes=sql.encode("utf-8"), timeout=timeout, what=f"psql {dbname}")


def list_databases(app) -> list[str]:
    """Non-template databases on the local cluster, sorted by name."""
    rows = run_sql(app, "postgres",
                   "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY datname;")
    return [r[0] for r in rows if r and r[0]]


def server_version(app) -> str:
    """Local server version string (e.g. '17.2'), via SHOW server_version."""
    rows = run_sql(app, "postgres", "SHOW server_version;")
    return rows[0][0] if rows and rows[0] else ""


def wait_ready(app, timeout: float = 10.0) -> bool:
    """True once the local server answers a trivial query (polls up to ``timeout`` seconds)."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            run_sql(app, "postgres", "SELECT 1;", timeout=10)
            return True
        except PgToolError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)
