"""
Backup explorer API (/api/explore): look inside a night's dumps without
restoring them.

  GET /api/explore/files?night=&drive_id=                 files of a night copy (name, size, sha256)
  GET /api/explore/toc?night=&db=&drive_id=               pg_restore -l of one dump, as JSON
  GET /api/explore/csv?night=&db=&schema=&table=&drive_id= one table's data as a streamed CSV

Without drive_id the headset copy (SOURCE_ROOT/<night>/) is read directly.
With drive_id the drive must be in the dock and not used by a job (else 409);
it is mounted only for the duration of the request (for CSV: until the last
byte has been streamed) through drive_manager.mounted(), so it is safe to pull
again as soon as the response is complete.

TOC results are cached in-process keyed by (real path, mtime, size): the dumps
are immutable once written, and pg_restore -l of a large dump takes seconds.
schema/table for CSV export are validated by membership in that dump's TOC
(TABLE DATA entries), never by pattern, so any real identifier works and
nothing else can be passed to pg_restore.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack

from flask import Blueprint, Response, current_app, jsonify, request, stream_with_context

from app import db
from app.models import Drive, DriveNight, SourceNight
from app.routes._helpers import DB_NAME_RE, err, parse_night
from app.services import jobs

logger = logging.getLogger(__name__)

explore_bp = Blueprint("explore", __name__)

TOC_CACHE_SIZE = 16
# A parsed TOC costs about 375 bytes per entry: bound the cache by entries as well, so a
# few very large schemas cannot keep hundreds of MB alive for the life of the process.
TOC_CACHE_MAX_ENTRIES = 200_000
_toc_cache: "OrderedDict[tuple, dict]" = OrderedDict()
_cache_lock = threading.Lock()
_FILENAME_BAD = re.compile(r"[^A-Za-z0-9._-]+")
# Object types shown in the schema tree (everything else is only counted).
TREE_TYPES = ("TABLE", "VIEW", "MATERIALIZED VIEW", "SEQUENCE", "FUNCTION", "TYPE")


class _ExploreError(Exception):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


# ── Location of a night copy ─────────────────────────────────────────────

def _app():
    return current_app._get_current_object()


def _parse_common():
    night = parse_night(request.args.get("night"))
    if night is None:
        raise _ExploreError("night must be YYYY-MM-DD")
    raw = request.args.get("drive_id") or ""
    drive = None
    if raw:
        try:
            drive_id = int(raw)
        except ValueError:
            raise _ExploreError("invalid drive_id") from None
        drive = db.session.get(Drive, drive_id)
        if drive is None:
            raise _ExploreError(f"drive #{drive_id} not found", 404)
    return night, drive


def _check_drive_usable(drive: Drive, night) -> None:
    from app.services import drive_manager
    if not drive.present:
        raise _ExploreError(f"{drive.name} is not in the dock", 409)
    if drive.id in jobs.busy_drive_ids() or \
            (drive_manager.is_mounted(drive) and not drive_manager.held_by_request(drive)):
        raise _ExploreError(f"{drive.name} is in use by a job; try again when it has finished", 409)
    dn = DriveNight.query.filter(DriveNight.drive_id == drive.id, DriveNight.night == night).first()
    if dn is None:
        raise _ExploreError(f"{drive.name} has no copy of {night}", 404)


def _headset_dir(night) -> str:
    from app.services import source
    path = source.night_path(_app(), night)
    if not os.path.isdir(path):
        raise _ExploreError(f"night {night} is not on headset", 404)
    return path


def _drive_dir(mount_path: str, night) -> str:
    from app.services import drive_manager
    path = drive_manager.night_dir(mount_path, night)    # DriveError on a symlinked folder
    if not os.path.isdir(path):
        raise _ExploreError(f"night folder {night} not found on the drive", 404)
    return path


def _dump_path(night_dir: str, dbname: str) -> str:
    if not DB_NAME_RE.match(dbname or ""):
        raise _ExploreError("invalid database name")
    path = os.path.join(night_dir, f"{dbname}.dump")
    if not os.path.isfile(path) or os.path.islink(path):
        raise _ExploreError(f"{dbname}.dump not found in this night", 404)
    return path


# ── TOC (cached) ─────────────────────────────────────────────────────────

def cached_toc(app, dump_path: str) -> dict:
    """pgtools.toc() memoized by (realpath, mtime_ns, size)."""
    from app.services import pgtools
    real = os.path.realpath(dump_path)
    st = os.stat(real)
    key = (real, st.st_mtime_ns, st.st_size)
    with _cache_lock:
        hit = _toc_cache.get(key)
        if hit is not None:
            _toc_cache.move_to_end(key)
            return hit
    result = pgtools.toc(app, real)
    with _cache_lock:
        _toc_cache[key] = result
        _toc_cache.move_to_end(key)
        total = sum(len(v.get("entries") or ()) for v in _toc_cache.values())
        # The newest result is always kept, so the current request still benefits.
        while len(_toc_cache) > 1 and (len(_toc_cache) > TOC_CACHE_SIZE or total > TOC_CACHE_MAX_ENTRIES):
            _, old = _toc_cache.popitem(last=False)
            total -= len(old.get("entries") or ())
    return result


def clear_toc_cache() -> None:
    with _cache_lock:
        _toc_cache.clear()


def build_tree(toc: dict) -> list[dict]:
    """Schemas → object lists for the UI. Tables carry has_data (a TABLE DATA entry exists)."""
    entries = toc.get("entries") or []
    with_data = {(e["schema"], e["name"]) for e in entries if e.get("type") == "TABLE DATA"}
    schemas: dict[str, dict[str, list]] = {}
    for e in entries:
        t = e.get("type")
        if t == "SCHEMA":
            schemas.setdefault(e.get("name") or "-", {})
            continue
        if t not in TREE_TYPES:
            continue
        objs = schemas.setdefault(e.get("schema") or "-", {}).setdefault(t, [])
        item = {"name": e.get("name"), "owner": e.get("owner")}
        if t == "TABLE":
            item["has_data"] = (e.get("schema"), e.get("name")) in with_data
        objs.append(item)
    out = []
    for name in sorted(schemas):
        groups = schemas[name]
        for objs in groups.values():
            objs.sort(key=lambda o: str(o["name"]))
        out.append({"schema": name, "objects": {t: groups[t] for t in TREE_TYPES if t in groups},
                    "count": sum(len(v) for v in groups.values())})
    return out


def _toc_payload(night, dbname, drive, dump_path, toc: dict) -> dict:
    return {
        "night": night.isoformat(),
        "db": dbname,
        "source": "drive" if drive else "headset",
        "drive_id": drive.id if drive else None,
        "drive_name": drive.name if drive else None,
        "size_bytes": os.path.getsize(dump_path),
        "header": toc.get("header") or {},
        "counts": toc.get("counts") or {},
        "entry_count": len(toc.get("entries") or []),
        "tree": build_tree(toc),
    }


@explore_bp.errorhandler(_ExploreError)
def _explore_error(exc: _ExploreError):
    return err(str(exc), exc.code)


# At most this many pg_restore processes run for the explorer at once (headset has
# 4 GB RAM and gunicorn 8 threads); more requests get 429. A CSV export holds its
# slot (and the drive mount) until it has finished, but never longer than about
# CSV_MAX_SECONDS: a slow or stalled reader cannot keep an SSD mounted all day.
# gunicorn's gthread worker writes the response with a blocking socket and no timeout,
# so the limit has to be on the socket itself (a check between chunks never runs while
# a write to a reader that stopped reading is blocked).
EXPLORE_SLOTS = 2
CSV_MAX_SECONDS = 1800
CSV_SEND_TIMEOUT = 120         # one write that makes no progress for this long ends the download
_slots = threading.BoundedSemaphore(EXPLORE_SLOTS)


def _take_slot() -> None:
    if not _slots.acquire(blocking=False):
        raise _ExploreError("the backup explorer is busy with other requests; try again in a moment", 429)


@explore_bp.route("/toc", methods=["GET"])
def toc():
    from app.services import drive_manager
    from app.services.pgtools import PgToolError
    from app.services.drives.base import DriveError

    app = _app()
    night, drive = _parse_common()
    dbname = request.args.get("db") or ""
    if not DB_NAME_RE.match(dbname):
        raise _ExploreError("invalid database name")
    _take_slot()
    try:
        if drive is None:
            path = _dump_path(_headset_dir(night), dbname)
            return jsonify(_toc_payload(night, dbname, None, path, cached_toc(app, path)))
        _check_drive_usable(drive, night)
        with drive_manager.mounted(app, drive, holder="request") as mp:
            path = _dump_path(_drive_dir(mp, night), dbname)
            return jsonify(_toc_payload(night, dbname, drive, path, cached_toc(app, path)))
    except PgToolError as exc:
        return err(f"pg_restore could not read the dump: {exc}", 422)
    except DriveError as exc:
        return err(str(exc), 409)
    finally:
        _slots.release()


# ── Files of a night copy ────────────────────────────────────────────────

def _files_from_dir(night_dir: str, sums: dict) -> list[dict]:
    out = []
    for name in sorted(os.listdir(night_dir)):
        p = os.path.join(night_dir, name)
        if not os.path.isfile(p) or os.path.islink(p):
            continue
        out.append({"name": name, "size": os.path.getsize(p), "sha256": sums.get(name)})
    return out


@explore_bp.route("/files", methods=["GET"])
def files():
    from app.services import drive_manager, integrity, source, sync
    from app.services.drives.base import DriveError

    app = _app()
    night, drive = _parse_common()
    try:
        if drive is None:
            ndir = _headset_dir(night)
            sn = SourceNight.query.filter(SourceNight.night == night).first()
            sums = source.get_sums(sn) if sn else {}
            origin = (sn.sums_origin if sn else None) or "none"
            if not sums:
                try:
                    sums = integrity.read_sums(ndir) or {}
                    origin = "script" if sums else origin
                except ValueError:
                    sums = {}
            listing = _files_from_dir(ndir, sums)
            dbs = sorted(f["name"][:-5] for f in listing
                         if f["name"].endswith(".dump") and DB_NAME_RE.match(f["name"][:-5]))
            return jsonify({"night": night.isoformat(), "source": "headset", "drive_id": None,
                            "sums_origin": origin, "files": listing, "databases": dbs,
                            "manifest": None, "problems": (sn.to_dict()["problems"] if sn else [])})
        _check_drive_usable(drive, night)
        with drive_manager.mounted(app, drive, holder="request") as mp:
            ndir = _drive_dir(mp, night)
            manifest, problems = sync.load_manifest(ndir, night)
            if manifest is not None:
                sums = sync.manifest_sums(manifest)
                origin = "manifest"
            else:
                try:
                    sums = integrity.read_sums(ndir) or {}
                except ValueError as exc:
                    sums = {}
                    problems.append(f"SHA256SUMS unreadable: {exc}")
                origin = "SHA256SUMS" if sums else "none"
            listing = _files_from_dir(ndir, sums)
            dbs = (sync.manifest_databases(manifest) if manifest else
                   sorted(f["name"][:-5] for f in listing
                          if f["name"].endswith(".dump") and DB_NAME_RE.match(f["name"][:-5])))
            mf = None
            if manifest:
                mf = {k: manifest.get(k) for k in ("source_host", "source_path", "copied_at",
                                                   "verified_at", "app_version", "toc")}
            return jsonify({"night": night.isoformat(), "source": "drive", "drive_id": drive.id,
                            "drive_name": drive.name, "sums_origin": origin, "files": listing,
                            "databases": dbs, "manifest": mf, "problems": problems})
    except DriveError as exc:
        return err(str(exc), 409)
    except OSError as exc:
        return err(f"cannot read the night folder: {exc.strerror or exc}", 500)


# ── CSV export ───────────────────────────────────────────────────────────

def _csv_filename(night, dbname: str, schema: str, table: str) -> str:
    base = f"{night.isoformat()}_{dbname}_{schema}.{table}"
    base = _FILENAME_BAD.sub("_", base).strip("._") or "export"
    return base[:150] + ".csv"


@explore_bp.route("/csv", methods=["GET"])
def csv_export():
    from app.services import drive_manager, pgtools
    from app.services.drives.base import DriveError

    app = _app()
    night, drive = _parse_common()
    dbname = request.args.get("db") or ""
    schema = request.args.get("schema")
    table = request.args.get("table")
    if not DB_NAME_RE.match(dbname):
        raise _ExploreError("invalid database name")
    if not schema or not table:
        raise _ExploreError("schema and table are required")

    _take_slot()
    stack = ExitStack()
    stack.callback(_slots.release)
    released = {"done": False}

    def release():
        if not released["done"]:
            released["done"] = True
            stack.close()

    try:
        if drive is None:
            path = _dump_path(_headset_dir(night), dbname)
        else:
            _check_drive_usable(drive, night)
            mp = stack.enter_context(drive_manager.mounted(app, drive, holder="request"))
            path = _dump_path(_drive_dir(mp, night), dbname)
        toc = cached_toc(app, path)
        if (schema, table) not in set(pgtools.data_tables(toc)):
            raise _ExploreError(f"{schema}.{table} has no data in {dbname}.dump", 404)
        gen = pgtools.export_table_csv(app, path, schema, table)
        stack.callback(gen.close)
        try:
            first = next(gen)          # start pg_restore now so errors become a JSON response
        except StopIteration:
            first = b""
    except _ExploreError:
        release()
        raise
    except pgtools.PgToolError as exc:
        release()
        return err(f"pg_restore could not export the table: {exc}", 422)
    except DriveError as exc:
        release()
        return err(str(exc), 409)
    except BaseException:
        release()
        raise

    sock = request.environ.get("gunicorn.socket")
    deadline = time.monotonic() + CSV_MAX_SECONDS

    def arm() -> None:
        """Bound the next write: a blocked send raises socket.timeout, gunicorn closes this
        generator (→ release()) and drops the connection. Reset by gunicorn for the next
        request on a kept-alive connection."""
        left = deadline - time.monotonic()
        if left <= 0:
            logger.warning("CSV export of %s.%s stopped after %d s", schema, table, CSV_MAX_SECONDS)
            # Raise, not return: a cleanly ended response would look like a complete CSV.
            # gunicorn then never sends the final chunk and the browser reports a failed download.
            raise RuntimeError(f"CSV export exceeded {CSV_MAX_SECONDS} s; the download was cut off")
        if sock is not None:
            try:
                sock.settimeout(max(1.0, min(CSV_SEND_TIMEOUT, left)))
            except OSError:
                pass

    def stream():
        try:
            if first:
                arm()
                yield first
            for chunk in gen:
                arm()
                yield chunk
        finally:
            release()

    resp = Response(stream_with_context(stream()), mimetype="text/csv")
    resp.headers["Content-Disposition"] = f'attachment; filename="{_csv_filename(night, dbname, schema, table)}"'
    resp.headers["Cache-Control"] = "no-store"
    resp.call_on_close(release)   # also unmounts if the client went away before streaming began
    return resp
