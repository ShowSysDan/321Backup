"""
Restore a night's dumps into headset's LOCAL PostgreSQL (never production).

Two job handlers:

* ``run_verify_restore`` — the weekly proof that the SSDs hold usable backups.
  Picks the newest ``ok`` night on a drive that is in the dock (it must be at
  most ``VERIFY_MAX_AGE_HOURS`` old, counted from 02:00 local on the night's
  date), mounts the drive, re-checks the folder against its ``SHA256SUMS`` and
  restores every database:

    - ``VERIFY_MODE=sidebyside`` (default): into ``<db>_321verify`` next to the
      live test copy ``<db>``, then ``compare()`` the two and drop the
      ``_321verify`` copy (unless ``VERIFY_KEEP_DBS``);
    - ``VERIFY_MODE=replace``: over ``<db>`` itself with ``pg_restore --create``
      (exactly what the 02:00 refresh does), checked against the dump's TOC.

  One ``VerifyResult`` row per database.

* ``run_restore`` — recovery. A night from headset (``SOURCE_ROOT``) or from a
  drive in the dock, restored either as ``<db>_r<YYYYMMDD>`` (``suffix``) or
  over the original names (``replace``), optionally with ``globals.sql`` and
  optionally setting the *hold flag* first so the 02:00 refresh does not wipe
  the recovered databases (requires the patch in docs/SCRIPT_PATCH.md).

Restore semantics follow refresh-test-db.sh: an existing target is dropped
``WITH (FORCE)`` (PG13+); original names are recreated by ``pg_restore
--create -d postgres`` (keeps the dump's owner/encoding/locale); any other
name is created ``TEMPLATE template0`` and restored into. Owners are kept: if
a role the dump references is missing, ``globals.sql`` is applied first
("already exists" errors filtered). pg_restore runs without --exit-on-error;
a non-zero exit is counted and reported (database present, but check it).

Identifier safety: database names come only from dump file names / the TOC
header and must match ``DB_NAME_RE``; target names are built only from those
validated pieces; SQL identifiers are always double-quoted (or passed as psql
``:"var"`` variables); subprocesses always get argv lists.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import stat
import subprocess
import threading
import time
from contextlib import ExitStack
from datetime import date, datetime, time as dtime, timezone

from app import db
from app.models import Drive, DriveNight, SourceNight, VerifyResult
from app.routes._helpers import DB_NAME_RE, NIGHT_RE
from app.services import drive_manager, integrity, pgtools
from app.services import source as source_svc
from app.services.drives.base import DriveError
from app.services.events import event
from app.services.jobs import JobSkipped

logger = logging.getLogger(__name__)

VERIFY_SUFFIX = "_321verify"
MAX_IDENT = 63                      # PostgreSQL NAMEDATALEN - 1
STDERR_LOG_LINES = 200              # pg_restore stderr lines copied into the job log
GLOBALS_LOG_LINES = 50
REFRESH_SCRIPT = "/usr/local/bin/refresh-test-db.sh"
GLOBALS_NAME = "globals.sql"
PROTECTED_DBS = frozenset({"postgres", "template0", "template1"})
_CANCEL_CHECK_SECONDS = 2.0
_ERRORS_IGNORED_RE = re.compile(r"errors ignored on restore:\s*(\d+)")
_HOLD_RE = re.compile(r"^(.*) \[since (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z\]$")


class RestoreError(Exception):
    """A restore could not be performed (bad input, corrupt source, missing night...)."""


# ── Small helpers ────────────────────────────────────────────────────────

def _cfg(app, key, default=None):
    v = app.config.get(key, default)
    return default if v is None else v


def _int_cfg(app, key, default: int) -> int:
    try:
        return int(_cfg(app, key, default))
    except (TypeError, ValueError):
        return default


def _bool_cfg(app, key, default: bool) -> bool:
    v = _cfg(app, key, default)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _night_date(night) -> date:
    if isinstance(night, datetime):
        night = night.date()
    if isinstance(night, date):
        return night
    s = str(night or "")
    if not NIGHT_RE.match(s):
        raise RestoreError(f"invalid night {night!r} (expected YYYY-MM-DD)")
    try:
        return date.fromisoformat(s)
    except ValueError as exc:
        raise RestoreError(f"invalid night {night!r}") from exc


def _valid_db(name: str) -> str:
    if not isinstance(name, str) or not DB_NAME_RE.match(name):
        raise RestoreError(f"invalid database name {name!r}")
    return name


def quote_ident(name: str) -> str:
    """SQL identifier quoting: wrap in double quotes, double any embedded quote."""
    return '"' + str(name).replace('"', '""') + '"'


def target_name(base: str, suffix: str) -> str:
    """``base + suffix`` truncated (base side) to PostgreSQL's 63-byte identifier limit."""
    _valid_db(base)
    if not re.match(r"^[A-Za-z0-9_\-]{1,40}$", suffix):
        raise RestoreError(f"invalid suffix {suffix!r}")
    name = base[:MAX_IDENT - len(suffix)] + suffix
    return _valid_db(name)


def _throttled_cancel(ctx):
    """cancel_cb for long loops: hits the DB at most every couple of seconds."""
    last = [0.0]

    def cb():
        now = time.monotonic()
        if now - last[0] >= _CANCEL_CHECK_SECONDS:
            last[0] = now
            ctx.check_cancel()
    return cb


def _fmt_bytes(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def dumps_in_dir(path: str) -> list[str]:
    """Database names of the ``<db>.dump`` files in a night folder (invalid names skipped)."""
    out = []
    try:
        names = os.listdir(path)
    except OSError as exc:
        raise RestoreError(f"cannot list {path}: {exc.strerror or exc}") from exc
    for n in names:
        if n.endswith(".dump") and os.path.isfile(os.path.join(path, n)):
            stem = n[:-len(".dump")]
            if DB_NAME_RE.match(stem):
                out.append(stem)
    return sorted(out)


# ── Local cluster primitives ─────────────────────────────────────────────

def database_exists(app, name: str) -> bool:
    rows = pgtools.run_sql(app, "postgres",
                           "SELECT 1 FROM pg_database WHERE datname = :'name';",
                           params={"name": _valid_db(name)})
    return bool(rows)


def drop_database(app, name: str) -> None:
    """DROP DATABASE IF EXISTS "name" WITH (FORCE) — terminates its sessions (PG13+)."""
    _valid_db(name)
    if name in PROTECTED_DBS:
        raise RestoreError(f"refusing to drop {name}")
    pgtools.exec_sql(app, "postgres", 'DROP DATABASE IF EXISTS :"name" WITH (FORCE);',
                     params={"name": name})


def create_database(app, name: str) -> None:
    _valid_db(name)
    pgtools.exec_sql(app, "postgres", 'CREATE DATABASE :"name" TEMPLATE template0;',
                     params={"name": name})


def _existing_roles(app) -> set[str]:
    return {r[0] for r in pgtools.run_sql(app, "postgres", "SELECT rolname FROM pg_roles;") if r and r[0]}


def missing_roles(app, toc: dict) -> list[str]:
    """Owners referenced by TOC entries that do not exist on the local cluster."""
    owners = {e.get("owner") for e in toc.get("entries", []) if e.get("owner")}
    return sorted(owners - _existing_roles(app))


def apply_globals(app, ctx, globals_path: str) -> dict:
    """Apply a ``pg_dumpall -g`` file to the local cluster with psql (no ON_ERROR_STOP).
    "already exists" errors are expected and only counted; other errors are logged
    as warnings. Returns {"ignored": n, "errors": n}."""
    if not os.path.isfile(globals_path):
        raise RestoreError(f"{GLOBALS_NAME} not found at {globals_path}")
    argv = [pgtools.bin(app, "psql"), "-X", "-w", "-q", *pgtools.psql_conn_args(app),
            "-d", "postgres", "-f", globals_path]
    try:
        cp = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, env=pgtools._env(), timeout=900, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RestoreError(f"applying {GLOBALS_NAME} failed: {exc}") from exc
    ignored = errors = logged = 0
    for line in cp.stderr.decode("utf-8", "replace").splitlines():
        if "ERROR:" not in line and "FATAL:" not in line:
            continue
        if "already exists" in line:
            ignored += 1
            continue
        errors += 1
        if logged < GLOBALS_LOG_LINES:
            ctx.warn(f"globals: {line.strip()}")
            logged += 1
    if cp.returncode != 0:
        raise RestoreError(f"psql could not apply {GLOBALS_NAME} (exit {cp.returncode})")
    msg = f"applied {GLOBALS_NAME}: {ignored} 'already exists' error(s) ignored"
    if errors:
        ctx.warn(f"{msg}, {errors} other error(s)")
    else:
        ctx.info(msg)
    return {"ignored": ignored, "errors": errors}


def pg_restore(app, ctx, dump_path: str, dbname: str, create: bool = False) -> dict:
    """Run pg_restore into the local cluster.

    ``create=False``: restore into the existing database ``dbname``.
    ``create=True``:  ``--create -d postgres`` — pg_restore creates the database named in
    the dump (``dbname`` is only used for messages).
    stderr is streamed into the job log (first STDERR_LOG_LINES lines). Cancellation is
    polled; on cancel pg_restore is stopped and JobCancelled propagates.
    Returns {"rc", "errors", "stderr_lines"}; a non-zero rc is NOT an exception
    (same semantics as the 02:00 script: the database is there, but check it)."""
    jobs = max(1, _int_cfg(app, "RESTORE_JOBS", 2))
    argv = [pgtools.bin(app, "pg_restore"), *pgtools.psql_conn_args(app), "-w", "-j", str(jobs)]
    argv += ["--create", "-d", "postgres"] if create else ["-d", _valid_db(dbname)]
    argv.append(dump_path)
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, env=pgtools._env())
    except OSError as exc:
        raise RestoreError(f"cannot run pg_restore: {exc}") from exc

    lines: "queue.Queue[str | None]" = queue.Queue()

    def _reader():
        try:
            for raw in iter(proc.stderr.readline, b""):
                lines.put(raw.decode("utf-8", "replace").rstrip("\n"))
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)

    reader = threading.Thread(target=_reader, daemon=True, name="pg_restore-stderr")
    reader.start()
    total = logged = error_lines = 0
    ignored = None

    def _drain():
        nonlocal total, logged, error_lines, ignored
        while True:
            try:
                line = lines.get_nowait()
            except queue.Empty:
                return
            if line is None or not line.strip():
                continue
            total += 1
            m = _ERRORS_IGNORED_RE.search(line)
            if m:
                ignored = int(m.group(1))
            elif "error:" in line or "ERROR:" in line:
                error_lines += 1
            if logged < STDERR_LOG_LINES:
                ctx.log(f"pg_restore {dbname}: {line}", "WARNING" if ("error" in line.lower()) else "INFO")
                logged += 1

    last_cancel = 0.0
    try:
        while True:
            try:
                rc = proc.wait(timeout=1.0)
                break
            except subprocess.TimeoutExpired:
                pass
            _drain()
            if time.monotonic() - last_cancel >= _CANCEL_CHECK_SECONDS:
                last_cancel = time.monotonic()
                ctx.check_cancel()
    except BaseException:
        pgtools._stop(proc)
        raise
    finally:
        reader.join(timeout=10)
        if proc.stderr:
            proc.stderr.close()
    _drain()
    if total > logged:
        ctx.warn(f"pg_restore {dbname}: {total - logged} more stderr line(s) not shown")
    errors = ignored if ignored is not None else error_lines
    if rc != 0 and errors == 0:
        errors = 1
    return {"rc": rc, "errors": errors, "stderr_lines": total}


# ── Comparison ───────────────────────────────────────────────────────────

_USER_NS = ("n.nspname NOT IN ('pg_catalog', 'information_schema') "
            "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%'")

_TABLES_SQL = f"""
SELECT n.nspname, c.relname, c.relkind
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p') AND {_USER_NS}
ORDER BY 1, 2;
"""

_OBJECTS_SQL = f"""
SELECT
  (SELECT count(*) FROM pg_namespace n WHERE {_USER_NS}),
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relkind = 'v' AND {_USER_NS}),
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relkind = 'm' AND {_USER_NS}),
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relkind = 'S' AND {_USER_NS}),
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relkind IN ('i', 'I') AND {_USER_NS}),
  (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE {_USER_NS}),
  pg_database_size(current_database());
"""
_OBJECT_KEYS = ("schemas", "views", "matviews", "sequences", "indexes", "functions")


def db_stats(app, dbname: str, count_rows: bool = True) -> dict:
    """{"tables": {(schema, name): relkind}, "rows": {(schema, name): n} (regular tables only;
    partitioned parents are structure — their rows live in the leaf partitions),
    "objects": {...}, "size": bytes}."""
    tables = {(r[0], r[1]): r[2] for r in pgtools.run_sql(app, dbname, _TABLES_SQL)}
    obj = pgtools.run_sql(app, dbname, _OBJECTS_SQL)
    row = obj[0] if obj else (0,) * (len(_OBJECT_KEYS) + 1)
    objects = {k: int(row[i] or 0) for i, k in enumerate(_OBJECT_KEYS)}
    size = int(row[len(_OBJECT_KEYS)] or 0)
    rows: dict = {}
    if count_rows:
        regular = [k for k, kind in tables.items() if kind == "r"]
        if regular:
            sql = "".join(f"SELECT count(*) FROM {quote_ident(s)}.{quote_ident(t)};\n" for s, t in regular)
            res = pgtools.run_sql(app, dbname, sql, timeout=6 * 3600)
            if len(res) != len(regular):
                raise pgtools.PgToolError(f"row count query on {dbname} returned {len(res)} rows "
                                          f"for {len(regular)} tables")
            rows = {k: int(r[0]) for k, r in zip(regular, res)}
    return {"tables": tables, "rows": rows, "objects": objects, "size": size}


def _tname(key) -> str:
    return f"{key[0]}.{key[1]}"


def compare(app, restored_db: str, reference_db: str | None, toc: dict, count_rows: bool = True) -> dict:
    """Compare a restored database with the dump's TOC and (if it exists locally) a
    reference database.

    Checks: every TOC ``TABLE`` exists in the restored db; exact per-table row counts
    equal the reference's; no ``TABLE DATA`` table restored empty while the reference
    has rows; database size within VERIFY_SIZE_TOLERANCE_PCT of the reference.

    Returns a dict with ``ok`` (no issue at all), ``severity`` (ok|warning|failed:
    *failed* = tables missing or restored empty; *warning* = only row-count / size /
    object-count differences, which testers' changes to the live copy explain),
    ``mismatches`` [{table, restored, reference, issue}], counts, sizes and ``detail``."""
    _valid_db(restored_db)
    ref_exists = False
    if reference_db:
        _valid_db(reference_db)
        ref_exists = reference_db != restored_db and database_exists(app, reference_db)
    count_rows = count_rows or ref_exists

    expected = {(e["schema"], e["name"]) for e in toc.get("entries", []) if e.get("type") == "TABLE"}
    with_data = {(e["schema"], e["name"]) for e in toc.get("entries", []) if e.get("type") == "TABLE DATA"}

    rst = db_stats(app, restored_db, count_rows=count_rows)
    ref = db_stats(app, reference_db, count_rows=True) if ref_exists else None

    mismatches: list[dict] = []
    missing = sorted(expected - set(rst["tables"]))
    for k in missing:
        mismatches.append({"table": _tname(k), "restored": None,
                           "reference": ref["rows"].get(k) if ref else None, "issue": "missing"})

    empty = 0
    if ref is not None:
        for k in sorted(set(rst["rows"]) | set(ref["rows"])):
            r_n, f_n = rst["rows"].get(k), ref["rows"].get(k)
            if r_n is None and k not in rst["tables"]:
                if k not in expected:
                    mismatches.append({"table": _tname(k), "restored": None, "reference": f_n,
                                       "issue": "only in reference"})
                continue
            if f_n is None:
                if k not in ref["tables"]:
                    mismatches.append({"table": _tname(k), "restored": r_n, "reference": None,
                                       "issue": "not in reference"})
                continue
            if r_n == f_n:
                continue
            if r_n == 0 and f_n > 0 and k in with_data:
                empty += 1
                mismatches.append({"table": _tname(k), "restored": 0, "reference": f_n,
                                   "issue": "restored empty"})
            else:
                mismatches.append({"table": _tname(k), "restored": r_n, "reference": f_n,
                                   "issue": "row count"})

    issues: list[str] = []
    if missing:
        issues.append(f"{len(missing)} table(s) from the dump missing after restore")
    if empty:
        issues.append(f"{empty} table(s) restored empty while the reference has rows")
    rc_diff = sum(1 for m in mismatches if m["issue"] == "row count")
    if rc_diff:
        issues.append(f"{rc_diff} table(s) with different row counts")
    struct = sum(1 for m in mismatches if m["issue"] in ("only in reference", "not in reference"))
    if struct:
        issues.append(f"{struct} table(s) present in only one of the databases")

    size_pct = None
    tol = _int_cfg(app, "VERIFY_SIZE_TOLERANCE_PCT", 10)
    if ref is not None:
        size_pct = abs(rst["size"] - ref["size"]) * 100.0 / max(ref["size"], 1)
        if size_pct > tol:
            issues.append(f"size differs by {size_pct:.1f}% (> {tol}%): "
                          f"{_fmt_bytes(rst['size'])} vs {_fmt_bytes(ref['size'])}")
        obj_diff = [f"{k} {rst['objects'][k]}≠{ref['objects'][k]}" for k in _OBJECT_KEYS
                    if rst["objects"][k] != ref["objects"][k]]
        if obj_diff:
            issues.append("object counts differ: " + ", ".join(obj_diff))

    severity = "failed" if (missing or empty) else ("warning" if issues else "ok")
    mode = (f"compared with {reference_db}" if ref is not None else
            "checked against the dump TOC only" + (f" (reference {reference_db} not found locally)"
                                                    if reference_db and reference_db != restored_db else ""))
    detail = mode + (": " + "; ".join(issues) if issues else ": all checks passed")
    return {
        "ok": not issues,
        "severity": severity,
        "restored_db": restored_db,
        "reference_db": reference_db if ref is not None else None,
        "reference_exists": ref is not None,
        "tables_expected": len(expected),
        "tables_restored": len(rst["tables"]),
        "tables_reference": len(ref["tables"]) if ref else None,
        "rows_restored": sum(rst["rows"].values()) if count_rows else None,
        "rows_reference": sum(ref["rows"].values()) if ref else None,
        "size_restored": rst["size"],
        "size_reference": ref["size"] if ref else None,
        "size_diff_pct": round(size_pct, 2) if size_pct is not None else None,
        "objects_restored": rst["objects"],
        "objects_reference": ref["objects"] if ref else None,
        "missing_tables": [_tname(k) for k in missing],
        "mismatches": mismatches,
        "issues": issues,
        "detail": detail,
    }


# ── Locating a night ─────────────────────────────────────────────────────

def _verify_night_dir(ctx, path: str, expected: dict | None, what: str) -> None:
    """Hash the folder against ``expected``; RestoreError on any problem."""
    if not expected:
        raise RestoreError(f"{what}: no SHA256SUMS to verify against")
    total, _ = integrity.dir_size(path)
    ctx.info(f"verifying {what} against SHA256SUMS ({len(expected)} files, {_fmt_bytes(total)})")
    problems = integrity.verify_dir(path, expected, cancel_cb=_throttled_cancel(ctx))
    if problems:
        for p in problems[:20]:
            ctx.error(f"{what}: {p}")
        raise RestoreError(f"{what} failed checksum verification ({len(problems)} problem(s)): "
                           + "; ".join(problems[:3]))
    ctx.info(f"{what}: all {len(expected)} files match SHA256SUMS")


def _drive_night_dir(mount: str, night: date) -> str:
    try:
        return drive_manager.night_dir(mount, night)
    except DriveError as exc:
        raise RestoreError(str(exc)) from exc


def _open_drive_night(app, ctx, stack: ExitStack, drive: Drive, night: date) -> str:
    """Mount (registered on ``stack``) and verify a drive's copy of ``night``; returns its path."""
    if not drive.present:
        raise RestoreError(f"drive {drive.name} is not in the dock")
    ctx.info(f"mounting drive {drive.name}")
    mount = stack.enter_context(drive_manager.mounted(app, drive, cancel_cb=ctx.check_cancel))
    path = _drive_night_dir(mount, night)
    if not os.path.isdir(path):
        raise RestoreError(f"night {night} not found on drive {drive.name}")
    try:
        sums = integrity.read_sums(path)
    except ValueError as exc:
        raise RestoreError(f"drive {drive.name} night {night}: malformed SHA256SUMS: {exc}") from exc
    try:
        _verify_night_dir(ctx, path, sums, f"drive {drive.name} night {night}")
    except RestoreError as exc:
        dn = DriveNight.query.filter_by(drive_id=drive.id, night=night).first()
        if dn is not None and sums:
            dn.status = "corrupt"
            dn.detail = str(exc)[:4000]
            db.session.commit()
            event("ERROR", "NIGHT_CORRUPT", str(exc), drive=drive.name, night=night.isoformat())
        raise
    return path


def _open_headset_night(app, ctx, night: date) -> str:
    path = source_svc.night_path(app, night)
    if not os.path.isdir(path):
        raise RestoreError(f"night {night} not found on headset ({path})")
    try:
        sums = integrity.read_sums(path)
    except ValueError as exc:
        raise RestoreError(f"{path}: malformed SHA256SUMS: {exc}") from exc
    origin = "script"
    if not sums:
        row = SourceNight.query.filter_by(night=night).first()
        sums = source_svc.get_sums(row) if row is not None else {}
        origin = "catalog"
    if sums:
        ctx.info(f"using {origin} checksums for headset night {night}")
        _verify_night_dir(ctx, path, sums, f"headset night {night}")
    else:
        ctx.warn(f"headset night {night} has no SHA256SUMS and was never checked by 321Backup: "
                 f"restoring WITHOUT checksum verification")
    return path


# ── Restore one database ─────────────────────────────────────────────────

def restore_database(app, ctx, night_dir: str, base: str, target: str | None,
                     globals_state: dict) -> dict:
    """Restore ``<night_dir>/<base>.dump``.

    ``target=None`` → replace mode: drop the dump's own database name and
    ``pg_restore --create``. Otherwise ``target`` (≠ base) is dropped if present,
    created from template0 and restored into.
    ``globals_state`` = {"path": str|None, "applied": bool} is shared across the
    databases of one job so globals.sql is applied at most once.
    Returns {"target", "toc", "rc", "errors", "seconds"}."""
    _valid_db(base)
    dump = os.path.join(night_dir, f"{base}.dump")
    if not os.path.isfile(dump):
        raise RestoreError(f"{base}.dump not found in {night_dir}")
    toc = pgtools.toc(app, dump)
    replace = target is None
    if replace:
        dump_db = (toc.get("header") or {}).get("dbname") or base
        if not DB_NAME_RE.match(dump_db):
            raise RestoreError(f"{base}.dump names database {dump_db!r}, which is not an allowed name")
        if dump_db != base:
            ctx.warn(f"{base}.dump was dumped from database {dump_db!r}; --create restores it under that name")
        target = dump_db
        if target in PROTECTED_DBS:
            raise RestoreError(f"refusing to replace system database {target}")
    else:
        _valid_db(target)
        if target == base or target in PROTECTED_DBS:
            raise RestoreError(f"refusing to restore {base} over {target}")

    missing = missing_roles(app, toc)
    if missing and not globals_state.get("applied"):
        gpath = globals_state.get("path")
        if gpath and os.path.isfile(gpath):
            ctx.warn(f"{base}: role(s) {', '.join(missing[:10])} missing locally — "
                     f"applying {GLOBALS_NAME} first")
            apply_globals(app, ctx, gpath)
            globals_state["applied"] = True
            missing = missing_roles(app, toc)
        else:
            ctx.warn(f"{base}: no {GLOBALS_NAME} available to create missing role(s)")
    if missing:
        ctx.warn(f"{base}: role(s) still missing: {', '.join(missing[:10])} — ownership of those "
                 f"objects will fail and be counted as restore errors")

    t0 = time.monotonic()
    if database_exists(app, target):
        # Expected when replacing or re-verifying; worth a warning when it may discard
        # an earlier recovery restore (<db>_rYYYYMMDD).
        ctx.log(f"dropping existing database {target} (WITH FORCE)",
                "INFO" if replace or target.endswith(VERIFY_SUFFIX) else "WARNING")
        drop_database(app, target)
    if replace:
        ctx.info(f"restoring {base} with pg_restore --create")
        res = pg_restore(app, ctx, dump, target, create=True)
    else:
        create_database(app, target)
        ctx.info(f"restoring {base} into {target}")
        res = pg_restore(app, ctx, dump, target, create=False)
    secs = time.monotonic() - t0
    if res["rc"] != 0:
        ctx.warn(f"pg_restore {base} → {target} exited {res['rc']} with {res['errors']} error(s): "
                 f"database present, but check it")
    else:
        ctx.info(f"restored {base} → {target} in {secs:.0f}s")
    return {"target": target, "toc": toc, "rc": res["rc"], "errors": res["errors"], "seconds": secs}


# ── Hold flag ────────────────────────────────────────────────────────────

DEFAULT_HOLD_PATH = "/var/lib/321backup/hold-refresh"
HOLD_MAX_BYTES = 4096


def _under(path: str, root) -> bool:
    if not root:
        return False
    root = os.path.realpath(str(root))
    return path == root or path.startswith(root.rstrip("/") + "/")


def _hold_path(app) -> str:
    """HOLD_FLAG_PATH, refused when it points somewhere a flag file must never be:
    inside the source dumps, the drive mounts / simulated drives, or onto the app's own
    database. (It can be edited from the unauthenticated settings page.)"""
    p = str(_cfg(app, "HOLD_FLAG_PATH", DEFAULT_HOLD_PATH) or "")
    if not os.path.isabs(p) or os.path.basename(p) in ("", ".", ".."):
        raise RestoreError(f"HOLD_FLAG_PATH must be an absolute file path: {p!r}")
    real = os.path.realpath(p)
    for key in ("SOURCE_ROOT", "MOUNT_ROOT", "SIM_DRIVE_ROOT"):
        if _under(real, app.config.get(key)):
            raise RestoreError(f"HOLD_FLAG_PATH {p} is inside {key}; refusing to use it")
    uri = str(app.config.get("SQLALCHEMY_DATABASE_URI") or "")
    if uri.startswith("sqlite:///"):
        dbfile = os.path.realpath(uri[len("sqlite:///"):])
        if real == dbfile or real.startswith(dbfile + "-"):
            raise RestoreError("HOLD_FLAG_PATH points at the app's own database; refusing to use it")
    return p


def _read_hold_file(path: str) -> str | None:
    """Text of an existing hold flag; None if absent. Raises RestoreError if ``path``
    exists but is not a hold flag (not a regular file, too big, or content that
    321Backup / the runbook would not have written) — such a file is never
    overwritten, deleted or shown."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise RestoreError(f"{path} exists and is not a regular file; not treating it as the hold flag")
    if st.st_size > HOLD_MAX_BYTES:
        raise RestoreError(f"{path} is too big to be a hold flag; not touching it")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
        text = f.read(HOLD_MAX_BYTES).strip()
    first = text.splitlines()[0] if text else ""
    # Empty (``touch``ed by hand) or one line, optionally in our own format.
    if text and ("\n" in text or "\x00" in text or (not _HOLD_RE.match(first) and len(first) > 300)):
        raise RestoreError(f"{path} does not look like a hold flag; not touching it")
    return text


def set_hold(app, on: bool, reason: str = "") -> None:
    """Create (atomically) or remove the hold flag read by the patched refresh-test-db.sh.
    Content: one line ``<reason> [since <UTC ISO>Z]`` (the script logs its first 200 bytes).
    An existing file is replaced or removed only if it is itself a hold flag."""
    path = _hold_path(app)
    _read_hold_file(path)           # refuses to clobber/remove anything that is not a hold flag
    if on:
        clean = " ".join(str(reason or "held from the 321Backup UI").split())[:150]
        since = datetime.utcnow().replace(microsecond=0).isoformat()
        parent = os.path.dirname(path)
        if path == DEFAULT_HOLD_PATH:
            os.makedirs(parent, exist_ok=True)
        elif not os.path.isdir(parent):
            raise RestoreError(f"folder {parent} for HOLD_FLAG_PATH does not exist")
        tmp = f"{path}.tmp.{os.getpid()}"
        if os.path.lexists(tmp):
            os.unlink(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"{clean} [since {since}Z]\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        integrity.fsync_dir(parent)
        event("WARNING", "HOLD_ON", f"02:00 refresh is HELD: {clean}", path=path)
    else:
        existed = os.path.lexists(path)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        event("INFO", "HOLD_OFF", "02:00 refresh hold released" if existed else "hold was not set",
              path=path)


def hold_status(app) -> dict:
    """{on, reason, since (ISO UTC 'Z' or None), path, script_patched}."""
    path = _hold_path(app)
    out = {"on": False, "reason": "", "since": None, "path": path, "script_patched": False}
    try:
        text = _read_hold_file(path)
        if text is not None:
            out["on"] = True
            m = _HOLD_RE.match(text.splitlines()[0] if text else "")
            if m:
                out["reason"], out["since"] = m.group(1), m.group(2) + "Z"
            else:
                out["reason"] = text[:200]
                try:
                    out["since"] = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).replace(
                        microsecond=0, tzinfo=None).isoformat() + "Z"
                except OSError:
                    pass
    except RestoreError as exc:
        out["on"] = os.path.lexists(path)
        out["reason"] = f"({exc})"
    except OSError as exc:
        out["on"] = os.path.lexists(path)
        out["reason"] = f"(unreadable: {exc.strerror or exc})"
    try:
        with open(REFRESH_SCRIPT, "r", encoding="utf-8", errors="replace") as f:
            out["script_patched"] = path in f.read()
    except OSError:
        out["script_patched"] = False
    return out


# ── Coordination with the 02:00 refresh ──────────────────────────────────

REFRESH_GUARD_FROM = dtime(1, 45)     # stop starting work shortly before the 02:00 run
REFRESH_STARTS = dtime(2, 0)
REFRESH_MAX_RUNNING = dtime(8, 0)     # a "running" night after this is a crashed run, not a live one
_clock = datetime.now                 # host local time (tests pin it)


def refresh_conflict(app, now: datetime | None = None) -> str | None:
    """Why restoring/comparing against the local test databases is unsafe right now, or None.

    refresh-test-db.sh drops and rebuilds the test databases at 02:00 (host local time).
    A verify that compares against them, or a replace restore, must not overlap it:
    from 01:45 until the refresh log shows today's run finished."""
    now = now or _clock()
    if REFRESH_GUARD_FROM <= now.time() < REFRESH_STARTS:
        return "the 02:00 refresh-test-db.sh run starts at 02:00"
    if now.time() < REFRESH_MAX_RUNNING:
        try:
            status = source_svc.refresh_log_statuses(app).get(now.date().isoformat())
        except Exception:          # an unreadable log must not block restores
            status = None
        if status == "running":
            return f"refresh-test-db.sh is running (night {now.date().isoformat()})"
    return None


# ── Job: weekly verify restore ───────────────────────────────────────────

def _pick_drive_night(app, night: date | None, drive_id: int | None) -> tuple[Drive, DriveNight]:
    q = (DriveNight.query.join(Drive, Drive.id == DriveNight.drive_id)
         .filter(Drive.present.is_(True), DriveNight.status == "ok"))
    if drive_id is not None:
        drive = db.session.get(Drive, int(drive_id))
        if drive is None:
            raise RestoreError(f"drive #{drive_id} does not exist")
        if not drive.present:
            raise RestoreError(f"drive {drive.name} is not in the dock")
        q = q.filter(DriveNight.drive_id == drive.id)
    if night is not None:
        q = q.filter(DriveNight.night == night)
    dn = q.order_by(DriveNight.night.desc(), DriveNight.verified_at.desc()).first()
    if dn is None:
        if Drive.query.filter(Drive.present.is_(True)).count() == 0:
            raise RestoreError("no SSD in the dock: the weekly verify restore could not run")
        where = f"drive #{drive_id}" if drive_id is not None else "any SSD in the dock"
        raise RestoreError(f"no verified night{f' {night}' if night else ''} on {where}")
    return dn.drive, dn


def _record_target(ctx, drive_id: int | None, night: date) -> None:
    """Store the drive/night a job works on in its Job row: the UI shows it, and a drive
    referenced by a running job counts as busy (never safe to pull mid-restore)."""
    job = ctx.job
    if job is None:
        return
    changed = False
    if drive_id is not None and job.drive_id != drive_id:
        job.drive_id = drive_id
        changed = True
    if job.night != night:
        job.night = night
        changed = True
    if changed:
        db.session.commit()


def run_verify_restore(ctx, night=None, drive_id=None) -> str:
    """Job handler: prove the newest night on a docked SSD restores and matches.

    Skipped (not failed) when no SSD is docked or the 02:00 refresh is about to run or
    running; a refresh window reached half way stops before the next database."""
    app = ctx.app
    want = _night_date(night) if night else None
    if drive_id is None and Drive.query.filter(Drive.present.is_(True)).count() == 0:
        event("WARNING", "VERIFY_NO_DRIVE", "weekly verify restore skipped: no SSD in the dock")
        raise JobSkipped("no SSD in the dock: dock a synced SSD and run the verify from the Verify page")
    conflict = refresh_conflict(app)
    if conflict:
        event("WARNING", "VERIFY_POSTPONED", f"verify restore skipped: {conflict}")
        raise JobSkipped(f"{conflict}; not restoring next to the test databases now")
    drive, dn = _pick_drive_night(app, want, drive_id)
    nd = dn.night
    _record_target(ctx, drive.id, nd)
    mode = str(_cfg(app, "VERIFY_MODE", "sidebyside"))
    keep = _bool_cfg(app, "VERIFY_KEEP_DBS", False)
    if want is None:
        max_age = _int_cfg(app, "VERIFY_MAX_AGE_HOURS", 24)
        age_h = (datetime.now() - datetime(nd.year, nd.month, nd.day, 2, 0)).total_seconds() / 3600
        if age_h > max_age:
            raise JobSkipped(f"newest night on a docked SSD is {nd} ({drive.name}), {age_h:.0f} h old "
                             f"(> VERIFY_MAX_AGE_HOURS={max_age}): insert a freshly synced SSD")
    if mode == "replace" and hold_status(app)["on"]:
        raise JobSkipped("VERIFY_MODE=replace but the refresh hold is set (recovery in progress): "
                         "not overwriting the test databases")
    ctx.info(f"verify restore of night {nd} from drive {drive.name} (mode {mode})")

    results: list[tuple[str, str]] = []
    with ExitStack() as stack:
        path = _open_drive_night(app, ctx, stack, drive, nd)
        bases = dumps_in_dir(path)
        if not bases:
            raise RestoreError(f"night {nd} on {drive.name} contains no .dump files")
        gstate = {"path": os.path.join(path, GLOBALS_NAME), "applied": False}
        if mode != "replace":
            targets = {b: target_name(b, VERIFY_SUFFIX) for b in bases}
            if len(set(targets.values())) != len(targets):
                raise RestoreError("database names collide after truncation to 63 characters")
        ctx.progress(10)
        not_done: list[str] = []
        for i, base in enumerate(bases):
            ctx.check_cancel()
            conflict = refresh_conflict(app)
            if conflict:
                not_done = bases[i:]
                ctx.warn(f"stopping before {base}: {conflict}; not verified: {', '.join(not_done)}")
                break
            target = None if mode == "replace" else targets[base]
            vr = VerifyResult(job_id=ctx.job_id, night=nd, drive_id=drive.id, database=base,
                              ok=False, restored_name=target or base)
            status, cmp, restored = "failed", None, None
            try:
                restored = restore_database(app, ctx, path, base, target, gstate)
                vr.restored_name = restored["target"]
                reference = base if mode != "replace" else None
                vr.reference_name = reference
                cmp = compare(app, restored["target"], reference, restored["toc"], count_rows=True)
                status = cmp["severity"]
                late = refresh_conflict(app)
                if late and reference is not None and status == "failed" and not restored["errors"]:
                    # The reference was being dropped/rebuilt while we counted rows.
                    status = cmp["severity"] = "warning"
                    cmp["detail"] = f"inconclusive: {late} during the comparison; {cmp['detail']}"
                if restored["errors"]:
                    status = "failed"
                    cmp["issues"].insert(0, f"pg_restore reported {restored['errors']} error(s)")
                    cmp["detail"] = f"pg_restore reported {restored['errors']} error(s); {cmp['detail']}"
                vr.ok = status == "ok"
                for k in ("tables_expected", "tables_restored", "tables_reference", "rows_restored",
                          "rows_reference", "size_restored", "size_reference"):
                    setattr(vr, k, cmp[k])
                vr.mismatches = json.dumps(cmp["mismatches"][:1000])
                vr.detail = cmp["detail"][:4000]
            except (RestoreError, pgtools.PgToolError) as exc:
                vr.detail = f"restore failed: {exc}"[:4000]
                ctx.error(f"{base}: {exc}")
            finally:
                db.session.add(vr)
                db.session.commit()
                if mode != "replace" and not keep:
                    try:
                        drop_database(app, targets[base])
                    except (RestoreError, pgtools.PgToolError) as exc:
                        ctx.warn(f"could not drop {targets[base]}: {exc}")
            if cmp is not None:
                lvl = {"ok": "INFO", "warning": "WARNING"}.get(status, "ERROR")
                ctx.log(f"{base}: {status.upper()} — {cmp['detail']}", lvl)
                for m in cmp["mismatches"][:20]:
                    ctx.log(f"  {m['table']}: {m['issue']} (restored {m['restored']}, "
                            f"reference {m['reference']})", lvl)
            event({"ok": "INFO", "warning": "WARNING"}.get(status, "ERROR"), "VERIFY_RESULT",
                  vr.detail or "", db=base, night=nd.isoformat(), drive=drive.name, status=status)
            results.append((base, status))
            ctx.progress(10 + 90 * (i + 1) / len(bases))

    failed = [b for b, s in results if s == "failed"]
    warned = [b for b, s in results if s == "warning"]
    if not results and not_done:
        raise JobSkipped(f"night {nd}: the 02:00 refresh window was reached before any database was verified")
    summary = (f"night {nd} from {drive.name}: {len(results) - len(failed) - len(warned)} ok, "
               f"{len(warned)} warning, {len(failed)} failed")
    if not_done:
        summary += f", {len(not_done)} not verified (02:00 refresh window)"
    if failed:
        raise RestoreError(f"{summary} ({', '.join(failed)})")
    if warned:
        ctx.warn(f"differences found in: {', '.join(warned)} (the live test copy may have been "
                 f"changed by testers since 02:00)")
    return summary


# ── Job: recovery restore ────────────────────────────────────────────────

def run_restore(ctx, source: str, night, drive_id=None, databases=None, mode: str = "suffix",
                include_globals: bool = False, hold: bool = False) -> str:
    """Job handler: restore a night into the local cluster for recovery."""
    app = ctx.app
    if source not in ("headset", "drive"):
        raise RestoreError(f"invalid source {source!r} (headset|drive)")
    if mode not in ("suffix", "replace"):
        raise RestoreError(f"invalid mode {mode!r} (suffix|replace)")
    if mode == "replace":
        conflict = refresh_conflict(app)
        if conflict:
            raise RestoreError(f"{conflict}: a replace restore would fight it over the same "
                               "databases. Wait until the refresh is done (or use suffix mode).")
    nd = _night_date(night)
    _record_target(ctx, int(drive_id) if source == "drive" and drive_id is not None else None, nd)
    if databases is not None:
        if not isinstance(databases, (list, tuple)):
            raise RestoreError("databases must be a list")
        databases = [_valid_db(d) for d in databases]

    if hold:
        set_hold(app, True, f"recovery restore of {nd} (job {ctx.job_id})")
        ctx.warn(f"HOLD SET: the 02:00 refresh-test-db.sh run is PAUSED until the hold is released "
                 f"in 321Backup ({_hold_path(app)})")
        if not hold_status(app)["script_patched"]:
            ctx.warn(f"{REFRESH_SCRIPT} does not check the hold flag (see docs/SCRIPT_PATCH.md): "
                     f"the 02:00 refresh WILL still overwrite the test databases")

    with ExitStack() as stack:
        if source == "drive":
            if drive_id is None:
                raise RestoreError("drive_id is required for source 'drive'")
            drive = db.session.get(Drive, int(drive_id))
            if drive is None:
                raise RestoreError(f"drive #{drive_id} does not exist")
            path = _open_drive_night(app, ctx, stack, drive, nd)
            where = f"drive {drive.name}"
        else:
            path = _open_headset_night(app, ctx, nd)
            where = "headset"
        available = dumps_in_dir(path)
        bases = available if not databases else databases
        unknown = sorted(set(bases) - set(available))
        if unknown:
            raise RestoreError(f"not in night {nd}: {', '.join(unknown)}")
        if not bases:
            raise RestoreError(f"night {nd} on {where} contains no .dump files")

        suffix = f"_r{nd.strftime('%Y%m%d')}"
        targets = {b: (None if mode == "replace" else target_name(b, suffix)) for b in bases}
        if mode == "suffix" and len(set(targets.values())) != len(targets):
            raise RestoreError("database names collide after truncation to 63 characters")
        ctx.info(f"restoring {len(bases)} database(s) of night {nd} from {where}, mode {mode}: "
                 + ", ".join(f"{b} → {targets[b] or b}" for b in bases))

        gpath = os.path.join(path, GLOBALS_NAME)
        gstate = {"path": gpath, "applied": False}
        if include_globals:
            apply_globals(app, ctx, gpath)
            gstate["applied"] = True
        ctx.progress(10)

        done, problems = [], []
        for i, base in enumerate(bases):
            ctx.check_cancel()
            try:
                res = restore_database(app, ctx, path, base, targets[base], gstate)
                chk = compare(app, res["target"], None, res["toc"], count_rows=False)
                if chk["missing_tables"]:
                    problems.append(base)
                    ctx.error(f"{res['target']}: {len(chk['missing_tables'])} table(s) from the dump "
                              f"missing: {', '.join(chk['missing_tables'][:10])}")
                elif res["errors"]:
                    ctx.warn(f"{res['target']}: present ({chk['tables_restored']} tables, "
                             f"{_fmt_bytes(chk['size_restored'])}) but pg_restore reported "
                             f"{res['errors']} error(s) — check it")
                else:
                    ctx.info(f"{res['target']}: ok ({chk['tables_restored']} tables, "
                             f"{_fmt_bytes(chk['size_restored'])})")
                done.append(res["target"])
                event("WARNING" if res["errors"] else "INFO", "RESTORE_DB",
                      f"restored {base} from {nd} ({where})", db=res["target"], night=nd.isoformat())
            except (RestoreError, pgtools.PgToolError) as exc:
                problems.append(base)
                ctx.error(f"{base}: restore failed: {exc}")
            ctx.progress(10 + 90 * (i + 1) / len(bases))

    summary = f"night {nd} from {where} ({mode}): restored {', '.join(done) or 'nothing'}"
    if hold:
        summary += " — 02:00 refresh HELD"
    if problems:
        raise RestoreError(f"{summary}; FAILED: {', '.join(problems)}")
    return summary
