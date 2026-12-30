"""
Source catalog: the night folders written on headset by refresh-test-db.sh.

At 02:00 the refresh script writes ``SOURCE_ROOT/YYYY-MM-DD/`` (``globals.sql``
plus one ``<db>.dump`` per database, pg_dump -Fc) and logs to ``REFRESH_LOG``::

    2026-09-29 02:00:01 === refresh start -> /home/pgbackups/2026-09-29
    2026-09-29 02:00:02 dumping ProductionDatabase
    2026-09-29 02:14:40 ERROR: refresh aborted with exit 1 at line 40
    2026-09-29 02:31:07 === refresh done

``scan()`` mirrors every such folder into a ``SourceNight`` row and re-checks a
night (``check_night``) only when its folder changed, its log status changed or
it was never checked: every dump must list with ``pg_restore -l`` AND decompress
end to end (always, whatever FULL_READ_VERIFY says: it catches a truncated dump
whose TOC still lists), must carry table data when it has tables (a schema-only
dump is refused), globals.sql
must contain roles, and the folder must match a ``SHA256SUMS`` — the script's
own if it wrote one (``sums_origin='script'``), otherwise sums computed by the
app and kept in the catalog only (``sums_origin='app'``). The app NEVER writes
into SOURCE_ROOT.

``SourceNight.detail`` JSON::

    {"problems": [...], "warnings": [...], "sums": {name: hex}, "sizes": {name: bytes},
     "toc": {db: {archive_created, dbname, ..., table_count, table_data_count}},
     "sums_history": [{"sums": {...}, "until": "<UTC ISO>"}, ...]}

``sums_history`` keeps the earlier checksums of a night whose folder was rewritten
under the same date (someone re-ran the refresh by hand). A drive copy made before
the rewrite still matches one of them, so it stays restorable (DL-1).

``valid`` means the folder itself is intact (no problems). Whether the refresh
run finished cleanly is ``log_status``; ``eligible_nights`` combines both.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import re
from datetime import date, datetime, timedelta

from app import db
from app.models import SourceNight
from app.routes._helpers import DB_NAME_RE
from app.services import integrity, pgtools
from app.services.events import event

logger = logging.getLogger(__name__)

NIGHT_RE = r"^\d{4}-\d{2}-\d{2}$"
_NIGHT_RE = re.compile(NIGHT_RE)
GLOBALS_NAME = "globals.sql"
FUTURE_NIGHT_DAYS = 1           # folders dated later than tomorrow are ignored (wrong clock)
_future_reported: set[str] = set()

_TS = r"^(\d{4}-\d{2}-\d{2})[ T]\d{2}:\d{2}:\d{2}\S*\s+"
_START_RE = re.compile(_TS + r"=== refresh start\b(?:\s*->\s*(\S.*?))?\s*$")
_DONE_RE = re.compile(_TS + r"=== refresh done\b")
_ERROR_RE = re.compile(_TS + r".*\bERROR:")


# ── Refresh log ──────────────────────────────────────────────────────────

def _read_log_text(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        logger.warning("cannot read refresh log %s: %s", path, exc)
        return None
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError) as exc:
            logger.warning("cannot decompress refresh log %s: %s", path, exc)
            return None
    return raw.decode("utf-8", "replace")


def parse_refresh_log_text(text: str) -> dict[str, str]:
    """Pure parser for refresh-log text → {"YYYY-MM-DD": "done"|"failed"|"running"}.

    A run starts at '=== refresh start -> <root>/<date>' (date from the folder name,
    else from the line's timestamp). An 'ERROR:' line marks the open run failed; '=== refresh
    done' closes it (done unless an ERROR was seen). A run interrupted by the next start is
    failed; the run still open at EOF is 'running' (or 'failed' if it already logged an
    ERROR). If a date has several runs, the last one wins."""
    result: dict[str, str] = {}
    cur: str | None = None
    cur_err = False
    for line in text.splitlines():
        m = _START_RE.match(line)
        if m:
            if cur is not None:
                result[cur] = "failed"            # previous run never finished
            target = (m.group(2) or "").strip().rstrip("/")
            night = os.path.basename(target) if target else ""
            cur = night if _NIGHT_RE.match(night) else m.group(1)
            cur_err = False
            result[cur] = "running"
            continue
        if cur is None:
            continue
        if _DONE_RE.match(line):
            result[cur] = "failed" if cur_err else "done"
            cur, cur_err = None, False
            continue
        if _ERROR_RE.match(line):
            cur_err = True
            result[cur] = "failed"
    if cur is not None:
        result[cur] = "failed" if cur_err else "running"
    return result


# path → ((st_ino, st_size, st_mtime_ns, st_ctime_ns), parsed). The log is read on every
# page render, health check and SSH readout refresh; it only changes a few times a night.
_log_cache: dict[str, tuple[tuple, dict[str, str]]] = {}


def parse_refresh_log(path: str) -> dict[str, str]:
    """Parse the refresh log at ``path`` (plain or gzip). Missing/unreadable → {}.
    The result is cached until the file's inode, size or mtime changes."""
    try:
        st = os.stat(path)
        key = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except OSError:
        _log_cache.pop(path, None)
        return {}
    hit = _log_cache.get(path)
    if hit is not None and hit[0] == key:
        return dict(hit[1])
    text = _read_log_text(path)
    res = parse_refresh_log_text(text) if text else {}
    if text is not None:            # an unreadable file is retried on the next call
        _log_cache[path] = (key, res)
    return dict(res)


def refresh_log_statuses(app) -> dict[str, str]:
    """Statuses from the rotated log (``<REFRESH_LOG>.1``) and the live log; the live log wins."""
    path = app.config.get("REFRESH_LOG") or ""
    if not path:
        return {}
    merged = parse_refresh_log(path + ".1")
    merged.update(parse_refresh_log(path))
    return merged


# ── Paths / helpers ──────────────────────────────────────────────────────

def _night_str(night) -> str:
    s = night.isoformat() if isinstance(night, date) else str(night or "")
    if not _NIGHT_RE.match(s):
        raise ValueError(f"invalid night {night!r}")
    date.fromisoformat(s)
    return s


def night_path(app, night) -> str:
    """Absolute folder of a night on headset: SOURCE_ROOT/YYYY-MM-DD (date or str accepted)."""
    root = app.config.get("SOURCE_ROOT") or "/home/pgbackups"
    return os.path.join(os.path.abspath(root), _night_str(night))


def get_sums(night_row: SourceNight) -> dict[str, str]:
    """name→sha256 for a checked night (script's or app's), {} if none known."""
    sums = night_row.detail_dict.get("sums") if night_row is not None else None
    return dict(sums) if isinstance(sums, dict) else {}


SUMS_HISTORY_MAX = 10
SHRINK_WARN_RATIO = 0.5         # a dump less than half the size of the previous night's is reported


def _lower(sums: dict) -> dict:
    return {str(k): str(v).lower() for k, v in (sums or {}).items()}


def sums_history(night_row: SourceNight) -> list[dict]:
    """Every earlier set of checksums recorded for the night (oldest first)."""
    h = night_row.detail_dict.get("sums_history") if night_row is not None else None
    out = []
    for e in h if isinstance(h, list) else []:
        if isinstance(e, dict) and isinstance(e.get("sums"), dict):
            out.append(e)
    return out


def sums_known(night_row: SourceNight, sums: dict) -> str | None:
    """Do ``sums`` equal headset's checksums for this night, now or at any earlier check?
    Returns "current", "earlier" or None."""
    if night_row is None or not sums:
        return None
    want = _lower(sums)
    cur = get_sums(night_row)
    if cur and _lower(cur) == want:
        return "current"
    for e in sums_history(night_row):
        if _lower(e["sums"]) == want:
            return "earlier"
    return None


def _carry_history(old: dict, new: dict) -> bool:
    """Copy sums_history from the night's previous detail into the new one, adding the
    previous sums when they differ from the new ones. Returns True when the night's
    content changed (previous sums known and different)."""
    hist = [e for e in (old.get("sums_history") or []) if isinstance(e, dict) and isinstance(e.get("sums"), dict)]
    prev = old.get("sums") if isinstance(old.get("sums"), dict) else {}
    changed = False
    if prev and _lower(prev) != _lower(new.get("sums") or {}):
        if not any(_lower(e["sums"]) == _lower(prev) for e in hist):
            hist.append({"sums": prev, "until": datetime.utcnow().replace(microsecond=0).isoformat() + "Z"})
        changed = bool(new.get("sums"))
    if hist:
        new["sums_history"] = hist[-SUMS_HISTORY_MAX:]
    return changed


def get_sizes(night_row: SourceNight) -> dict[str, int]:
    """name→size recorded when the night was checked, {} if unknown."""
    sizes = night_row.detail_dict.get("sizes") if night_row is not None else None
    return {k: int(v) for k, v in sizes.items()} if isinstance(sizes, dict) else {}


def _split_dumps(names: list[str]) -> tuple[list[str], list[str]]:
    """(valid database names, offending .dump file names)."""
    good, bad = [], []
    for n in names:
        if not n.endswith(".dump"):
            continue
        stem = n[:-len(".dump")]
        if DB_NAME_RE.match(stem):
            good.append(stem)
        else:
            bad.append(n)
    return sorted(good), sorted(bad)


def _stat_dir(path: str) -> tuple[float, int, int]:
    """(newest mtime of the folder or any top-level file, total bytes, file count).
    Including file mtimes catches a dump rewritten in place with the same size."""
    newest = os.stat(path).st_mtime
    size = count = 0
    with os.scandir(path) as it:
        for e in it:
            if e.is_file(follow_symlinks=False):
                st = e.stat(follow_symlinks=False)
                size += st.st_size
                count += 1
                newest = max(newest, st.st_mtime)
    return newest, size, count


def _ctx_log(ctx, msg: str, level: str = "INFO") -> None:
    if ctx is not None:
        ctx.log(msg, level)
    else:
        logger.log(logging.WARNING if level != "INFO" else logging.INFO, msg)


# ── Checking one night ───────────────────────────────────────────────────

def check_night(app, night: SourceNight, ctx=None, progress_cb=None) -> list[str]:
    """(Re)validate one night folder and update its row (caller commits). Returns problems.

    ``progress_cb(fraction)`` (0..1) follows the hashing; ``ctx`` (JobContext) is used
    for log lines and cancellation.

    ``checked_at`` is stamped only once the check has run to the end. ``ctx.log``
    commits the session while the check runs, so a check that is cancelled or killed
    half way must not leave a row that looks checked (``scan`` would then never look
    at the night again)."""
    problems = _check_night(app, night, ctx, progress_cb)
    night.checked_at = datetime.utcnow()
    return problems


def check_night_changed(app, night: SourceNight, old_detail: dict, ctx=None) -> None:
    """After a re-check: if the night's checksums changed and a drive holds a copy of the
    night, say so. Drive copies made before the change stay restorable (sums_history)
    and are NOT replaced by the sync."""
    from app.models import DriveNight
    copies = DriveNight.query.filter_by(night=night.night).all()
    if not copies:
        return
    names = ", ".join(sorted({c.drive.name for c in copies if c.drive is not None})) or "a drive"
    msg = (f"night {night.night.isoformat()} was rewritten on headset after it was copied to {names} "
           "(the refresh was run again under the same date?). The drive copies keep the earlier dump and "
           "stay restorable; headset now has a different one")
    _ctx_log(ctx, msg, "WARNING")
    event("WARNING", "NIGHT_CHANGED_ON_HEADSET", msg, night=night.night.isoformat())


def _previous_dump_sizes(night: SourceNight) -> dict[str, int]:
    """Sizes of the dumps of the newest earlier VALID night, for the shrink check."""
    prev = (SourceNight.query.filter(SourceNight.night < night.night, SourceNight.valid.is_(True))
            .order_by(SourceNight.night.desc()).first())
    return get_sizes(prev) if prev is not None else {}


def _check_night(app, night: SourceNight, ctx, progress_cb) -> list[str]:
    cancel_cb = ctx.check_cancel if ctx is not None else None
    ns = night.night.isoformat()
    path = night_path(app, night.night)
    problems: list[str] = []
    warnings: list[str] = []
    detail: dict = {"problems": problems, "warnings": warnings, "sums": {}, "sizes": {}, "toc": {}}
    old_detail = night.detail_dict

    if not os.path.isdir(path):
        problems.append("folder missing")
        night.present = False
        night.valid = False
        # Keep the checksums last seen: drive copies of a rotated night are checked against them.
        detail["sums"] = old_detail.get("sums") if isinstance(old_detail.get("sums"), dict) else {}
        detail["sizes"] = old_detail.get("sizes") if isinstance(old_detail.get("sizes"), dict) else {}
        _carry_history(old_detail, detail)
        night.detail = json.dumps(detail)
        return problems

    before = _stat_dir(path)
    names = integrity.list_data_files(path)
    dbs, bad = _split_dumps(names)
    night.databases = json.dumps(dbs)
    for n in bad:
        problems.append(f"unsupported dump file name: {n}")
    if not dbs:
        problems.append("no .dump files")
    problems.extend(pgtools.check_globals(os.path.join(path, GLOBALS_NAME)))

    if night.log_status == "running":
        problems.append("refresh still running")
        night.valid = False
        night.sums_origin = None
        detail["sizes"] = integrity.file_sizes(path, names)
        _carry_history(old_detail, detail)       # a re-run: the earlier sums go to the history
        night.detail = json.dumps(detail)
        return problems
    if night.log_status == "failed":
        warnings.append("refresh log reports an ERROR for this night")
    elif night.log_status == "unknown":
        warnings.append("night not found in the refresh log")

    for dbname in dbs:
        if cancel_cb:
            cancel_cb()
        dump = os.path.join(path, f"{dbname}.dump")
        try:
            t = pgtools.toc(app, dump)
        except pgtools.PgToolError as exc:
            problems.append(f"{dbname}.dump: pg_restore -l failed: {exc}")
            continue
        summary = pgtools.toc_summary(t)
        detail["toc"][dbname] = summary
        # Always, whatever FULL_READ_VERIFY says (this runs once per night): pg_restore -l
        # only reads the TOC at the start of the archive, so a dump cut short (disk full,
        # killed pg_dump) still lists fine. Decompressing it end to end does not.
        try:
            pgtools.full_read(app, dump, cancel_cb=cancel_cb)
        except pgtools.PgToolError as exc:
            problems.append(f"{dbname}.dump: unreadable: {exc}")
        if (summary.get("table_count") or 0) > 0 and not (summary.get("table_data_count") or 0):
            # pg_dump -s (or a wrong option): the dump restores to empty tables.
            problems.append(f"{dbname}.dump has {summary.get('table_count')} table(s) but no table data "
                            "(a schema-only dump?); it would restore empty tables")
        if summary.get("format") and summary["format"].upper() != "CUSTOM":
            problems.append(f"{dbname}.dump: format {summary['format']} (expected CUSTOM)")
        if summary.get("dbname") and summary["dbname"] != dbname:
            warnings.append(f"{dbname}.dump was dumped from database {summary['dbname']!r}")

    total = sum(integrity.file_sizes(path, names).values()) or 1
    _progress = (lambda done: progress_cb(done / total)) if progress_cb else None

    try:
        script_sums = integrity.read_sums(path)
    except ValueError as exc:
        script_sums = None
        problems.append(f"SHA256SUMS malformed: {exc}")
        night.sums_origin = None
    else:
        if script_sums is not None:
            night.sums_origin = "script"
            bad_sums = integrity.verify_dir(path, script_sums, cancel_cb=cancel_cb, progress_cb=_progress)
            problems.extend(f"SHA256SUMS: {p}" for p in bad_sums)
            detail["sums"] = script_sums
        else:
            _ctx_log(ctx, f"night {ns}: no SHA256SUMS from the refresh script; "
                          f"hashing {len(names)} file(s)")
            done = 0
            for name in names:
                fp = os.path.join(path, name)
                cb = (lambda n, b=done: _progress(b + n)) if _progress else None
                detail["sums"][name] = integrity.sha256_file(fp, cancel_cb=cancel_cb, progress_cb=cb)
                done += os.path.getsize(fp)
            night.sums_origin = "app"
    detail["sizes"] = integrity.file_sizes(path, names)
    prev_sizes = _previous_dump_sizes(night)
    for name, sz in detail["sizes"].items():
        before_sz = prev_sizes.get(name)
        if name.endswith(".dump") and before_sz and sz < before_sz * SHRINK_WARN_RATIO:
            msg = (f"{name} is {sz} bytes, less than half of the previous night's {before_sz} bytes: check that "
                   "the dump is complete")
            warnings.append(msg)
            event("WARNING", "NIGHT_SHRUNK", msg, night=ns)
    content_changed = _carry_history(old_detail, detail)

    after = _stat_dir(path)
    if after != before:
        problems.append("folder changed while it was being checked")
        # Keep the pre-check stats so the next scan sees a change and re-checks.
        night.dir_mtime, night.size_bytes, night.file_count = before

    night.valid = not problems
    night.detail = json.dumps(detail)
    if content_changed:
        check_night_changed(app, night, old_detail, ctx)
    return problems


# ── Scanning ─────────────────────────────────────────────────────────────

_checking: frozenset[date] = frozenset()     # nights the running scan() has still to check


def checking_nights() -> frozenset[date]:
    """Nights whose check is running or next in line right now, in this process. Their rows
    say ``valid=False`` meanwhile. Empty as soon as the scan ends, also when it crashed or
    was cancelled. Read this BEFORE the rows: a check that ends in between is then seen
    as finished, never as an unchecked night nobody is checking."""
    return _checking


def scan(app, ctx=None, force: bool = False, only=None, check: bool = True) -> list[SourceNight]:
    """Upsert the catalog from SOURCE_ROOT and return present nights, newest first.

    * ``dir_mtime`` is the newest mtime of the folder and its top-level files
    * every YYYY-MM-DD folder gets a row (``present=True``); rows whose folder vanished
      are kept with ``present=False``
    * ``log_status`` from the refresh log; a night no longer in the (rotated) log keeps
      its earlier done/failed status
    * ``check_night`` runs when the folder's mtime/size/file count or log status changed,
      when it was never checked, or with ``force`` (``only`` limits forced/any checks to
      that night); ``check=False`` only catalogs (cheap; for request handlers)
    """
    global _checking
    root = os.path.abspath(app.config.get("SOURCE_ROOT") or "/home/pgbackups")
    only_s = _night_str(only) if only else None
    logs = refresh_log_statuses(app)
    rows = {r.night: r for r in SourceNight.query.all()}

    found: dict[date, os.DirEntry] = {}
    latest_ok = date.today() + timedelta(days=FUTURE_NIGHT_DAYS)
    try:
        with os.scandir(root) as it:
            for e in it:
                if not _NIGHT_RE.match(e.name) or not e.is_dir(follow_symlinks=False):
                    continue
                try:
                    d = date.fromisoformat(e.name)
                except ValueError:
                    continue
                if d > latest_ok:
                    # A wrong clock at 02:00: such a folder would always look newest, hide a
                    # dead refresh from the staleness check and never be pruned.
                    _ctx_log(ctx, f"ignoring night folder {e.name}: it is dated in the future", "WARNING")
                    if e.name not in _future_reported:
                        _future_reported.add(e.name)
                        event("WARNING", "NIGHT_FUTURE", f"ignoring {os.path.join(root, e.name)}: dated in the "
                              "future (was the clock wrong at 02:00?)", night=e.name)
                    continue
                found[d] = e
    except FileNotFoundError:
        _ctx_log(ctx, f"source folder {root} does not exist", "WARNING")
    except OSError as exc:
        _ctx_log(ctx, f"cannot list source folder {root}: {exc}", "ERROR")
        raise

    to_check: list[SourceNight] = []
    was_valid: dict[date, bool] = {}
    for d, entry in sorted(found.items()):
        ds = d.isoformat()
        try:
            mtime, size, count = _stat_dir(entry.path)
        except OSError as exc:
            _ctx_log(ctx, f"night {ds}: cannot stat folder: {exc}", "WARNING")
            continue
        row = rows.get(d)
        new = row is None
        if new:
            row = SourceNight(night=d, path=entry.path, log_status="unknown", valid=False, present=True)
            db.session.add(row)
            rows[d] = row
            event("INFO", "NIGHT_FOUND", f"new source night {ds}", night=ds, size=size)
        log_status = logs.get(ds)
        if log_status is None:
            log_status = row.log_status if row.log_status in ("done", "failed") else "unknown"
        changed = (new or row.checked_at is None or not row.present
                   or row.dir_mtime != mtime or row.size_bytes != size or row.file_count != count
                   or row.log_status != log_status or row.path != entry.path)
        row.path = entry.path
        row.present = True
        row.log_status = log_status
        row.dir_mtime, row.size_bytes, row.file_count = mtime, size, count
        was_valid[d] = bool(row.valid) and row.checked_at is not None
        if changed:
            # The new folder stats are committed below, before the (slow) check runs.
            # Invalidate in the same commit: a check that is cancelled, crashes or is
            # never run (check=False) must leave the night "unchecked" so the next scan
            # checks it, never "valid" with stale sums or "invalid" for good.
            row.checked_at = None
            row.valid = False
        if check and (changed or force) and (only_s is None or only_s == ds):
            to_check.append(row)

    for d, row in rows.items():
        if d not in found and row.present:
            row.present = False
            event("INFO", "NIGHT_GONE", f"source night {d.isoformat()} no longer on headset",
                  night=d.isoformat())
    # Set before the commit that makes the rows 'not valid' visible to health().
    _checking = frozenset(r.night for r in to_check)
    try:
        db.session.commit()

        for i, row in enumerate(sorted(to_check, key=lambda r: r.night, reverse=True)):
            ds = row.night.isoformat()
            progress_cb = None
            if ctx is not None:
                base, span = i / len(to_check), 1 / len(to_check)
                progress_cb = lambda f, b=base, s=span: ctx.progress(100 * (b + s * min(f, 1.0)))  # noqa: E731
                ctx.progress(100 * base)
                ctx.check_cancel()
            try:
                problems = check_night(app, row, ctx=ctx, progress_cb=progress_cb)
            except Exception:
                db.session.rollback()
                raise
            db.session.commit()
            if problems:
                level = "INFO" if row.log_status == "running" else "WARNING"
                _ctx_log(ctx, f"night {ds}: " + "; ".join(problems), level)
                if level == "WARNING":
                    event("WARNING", "NIGHT_INVALID", "; ".join(problems)[:500], night=ds)
            else:
                _ctx_log(ctx, f"night {ds}: ok ({len(row.database_list)} database(s), "
                              f"sums by {row.sums_origin}, log {row.log_status})")
                if not was_valid.get(row.night):
                    event("INFO", "NIGHT_VALID", f"source night {ds} verified", night=ds)
    finally:
        _checking = frozenset()

    return (SourceNight.query.filter(SourceNight.present.is_(True))
            .order_by(SourceNight.night.desc()).all())


def eligible_nights(app) -> list[SourceNight]:
    """Nights that may be copied to drives, newest first: present, valid, not still running,
    and — when REQUIRE_REFRESH_DONE — logged as done."""
    q = SourceNight.query.filter(SourceNight.present.is_(True), SourceNight.valid.is_(True),
                                 SourceNight.night <= date.today() + timedelta(days=FUTURE_NIGHT_DAYS))
    if app.config.get("REQUIRE_REFRESH_DONE", True):
        q = q.filter(SourceNight.log_status == "done")
    else:
        q = q.filter(SourceNight.log_status != "running")
    return q.order_by(SourceNight.night.desc()).all()


# ── Job handler ──────────────────────────────────────────────────────────

def run_source_check(ctx, night=None, force: bool = False) -> str:
    """Job handler: scan SOURCE_ROOT (``night``/``force`` re-check one or all nights)."""
    app = ctx.app
    started = datetime.utcnow()
    root = app.config.get("SOURCE_ROOT")
    ctx.info(f"scanning {root}" + (f" (night {night})" if night else "") + (" [forced]" if force else ""))
    rows = scan(app, ctx=ctx, force=bool(force), only=night)
    if night:
        ns = _night_str(night)
        if not any(r.night.isoformat() == ns for r in rows):
            raise RuntimeError(f"night {ns} not found in {root}")
    valid = [r for r in rows if r.valid]
    running = [r for r in rows if r.log_status == "running"]
    invalid = [r for r in rows if not r.valid and r.log_status != "running"]
    eligible = eligible_nights(app)
    for r in invalid:
        if r.checked_at and r.checked_at >= started:
            continue  # already reported by scan() during this run
        problems = r.detail_dict.get("problems") or ["not checked"]
        ctx.warn(f"night {r.night.isoformat()} invalid: " + "; ".join(problems))
    ctx.progress(100)
    parts = [f"{len(rows)} night(s)", f"{len(valid)} valid", f"{len(eligible)} eligible"]
    if invalid:
        parts.append(f"{len(invalid)} invalid")
    if running:
        parts.append(f"{len(running)} in progress")
    if eligible:
        parts.append(f"newest eligible {eligible[0].night.isoformat()}")
    return ", ".join(parts)
