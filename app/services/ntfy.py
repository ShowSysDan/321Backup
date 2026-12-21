"""
ntfy push notifications for the problems that need a person now.

Syslog gets everything (every job step and event). ntfy (https://ntfy.sh or a
self-hosted server, NTFY_URL = the topic URL) gets only what is critical, so a
phone buzzes when it should and not for every copied night:

  * every problem that turns Uptime Kuma DOWN: kuma.core_problems() (a failed sync,
    e.g. a write or read error or no space, a corrupt copy, a failed scrub or verify
    restore, no fresh night copied or on headset...) and the alerts marked ``down``
    (a failing SSD, a drive removed too early, a filesystem that needs repair, a stuck
    job, a dead job runner or scheduler...);
  * the alerts marked ``notify``: a drive away from the dock too long, no fresh copy
    off-site (the drives are not being rotated out), sync retries used up;
  * one-off ERROR events that no lasting problem reports (EVENT_CODES), right away.

``check(app)`` runs every minute (scheduler job ntfy_check). A problem is sent once
it has been seen in two checks in a row (nothing is sent for what fixes itself within
a minute), again every NTFY_REPEAT_HOURS while it lasts (0 = once), and a "resolved"
message follows once it has been gone for two checks (NTFY_SEND_RESOLVED). What was
sent is kept in the database (app_settings row _NTFY_STATE), so a restart neither
repeats nor forgets it. A send that fails is tried again at the next check.

Problems are told apart by their text with dates and durations taken out
(``problem_key``), so "Blue-1 away for 15 days" is still the same problem a day later.

Sends have the Kuma push's safeguards: a hard deadline (a hanging server never holds
up a check or a job), no redirects, and a reply is never passed on except ntfy's own
JSON "error" text. The topic URL and the token are never logged, only the host.
"""
from __future__ import annotations

import base64
import json
import logging
import queue
import re
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

STATE_KEY = "_NTFY_STATE"          # AppSetting row (not in the settings schema)
CONFIRM_CHECKS = 2                 # seen (or gone) in this many checks in a row
MAX_PER_CHECK = 4                  # more new problems at once: the rest in one summary
TITLE_MAX = 120
BODY_MAX = 3000
PRIORITIES = {"urgent": "5", "high": "4", "default": "3", "low": "2"}
# ERROR events that are sent at once: things that happen once and that no lasting
# problem (kuma.core_problems / alerts.collect) reports afterwards.
EVENT_CODES = frozenset({
    "RESTORE_ROLLBACK_FAILED", "DRIVE_UNMOUNT_FAILED", "DRIVE_KEYS_PROBLEM",
    "WATCHDOG_WORKER_RESTARTED", "WATCHDOG_SCHEDULER", "JOB_LOST", "HOLD_LEFT_SET",
})
_OWN_PARAMS = {"title", "t", "priority", "prio", "p", "tags", "tag", "ta", "message", "m"}

_lock = threading.Lock()
_seen: dict[str, int] = {}         # not sent yet: checks in a row it was seen
_gone: dict[str, int] = {}         # sent: checks in a row it was not seen
_hanging: list[threading.Thread] = []
_fail_since: datetime | None = None
_fail_detail: str | None = None
_fail_host: str | None = None
_app = None
_queue: "queue.Queue[tuple[str, str]]" = queue.Queue(maxsize=50)
_thread: threading.Thread | None = None


@dataclass
class Problem:
    key: str
    title: str
    message: str


def set_app(app) -> None:
    """The app whose settings the event sender thread reads (create_app)."""
    global _app
    _app = app


def reset_state() -> None:
    """Forget in-memory state (tests)."""
    global _fail_since, _fail_detail, _fail_host
    with _lock:
        _seen.clear()
        _gone.clear()
        _fail_since = _fail_detail = _fail_host = None
    while not _queue.empty():
        try:
            _queue.get_nowait()
        except queue.Empty:
            break


def configured(app) -> bool:
    return bool(app is not None and (app.config.get("NTFY_URL") or "").strip())


# ── Sending ──────────────────────────────────────────────────────────────

def _host_label() -> str:
    try:
        return socket.gethostname() or "?"
    except Exception:
        return "?"


def _publish_url(base: str, title: str, priority: str, tags: str) -> str:
    parts = urllib.parse.urlsplit(base)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in _OWN_PARAMS]
    query += [("title", title), ("priority", priority)]
    if tags:
        query.append(("tags", tags))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                    urllib.parse.urlencode(query), parts.fragment))


def _auth_header(token: str) -> str | None:
    token = (token or "").strip()
    if not token:
        return None
    if ":" in token:                       # user:password
        return "Basic " + base64.b64encode(token.encode("utf-8")).decode("ascii")
    return f"Bearer {token}"


def _ntfy_error(body: str) -> str:
    """ntfy's own JSON error text ({"code":40101,"error":"unauthorized"}); any other
    reply is never passed on (the Test button must not read internal pages)."""
    try:
        data = json.loads(body)
    except ValueError:
        return ""
    if isinstance(data, dict):
        return " ".join(str(data.get("error") or "").split())[:120]
    return ""


def priority_of(app, level: str = "problem") -> str:
    if level == "resolved":
        return PRIORITIES["low"]
    return PRIORITIES.get(str(app.config.get("NTFY_PRIORITY") or "high"), "4")


def send(app, title: str, message: str, priority: str = "4", tags: str = "") -> tuple[bool, str]:
    """Publish one message to NTFY_URL. Returns (ok, detail); never raises and never takes
    longer than kuma.PUSH_DEADLINE seconds."""
    from app.services import kuma
    try:
        base = (app.config.get("NTFY_URL") or "").strip() if app is not None else ""
        if not base:
            return False, "no ntfy topic URL configured"
        parts = urllib.parse.urlsplit(base)
        host = parts.hostname or "?"
        if parts.scheme not in ("http", "https") or not parts.path.strip("/"):
            return False, "the ntfy topic URL must be http(s)://server/topic"
        title = " ".join(str(title or "").split())[:TITLE_MAX] or "321Backup"
        body = (str(message or "").strip() or title)[:BODY_MAX]
        body += f"\n\n321Backup on {_host_label()}"
        url = _publish_url(base, title, priority, tags)
        headers = {"User-Agent": f"321Backup/{app.config.get('APP_VERSION', '')}",
                   "Content-Type": "text/plain; charset=utf-8"}
        auth = _auth_header(app.config.get("NTFY_TOKEN") or "")
        if auth:
            headers["Authorization"] = auth
        req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST", headers=headers)
        try:
            code, _reply = kuma._request_with_deadline(req, host, pool=_hanging, name="ntfy-send")
        except urllib.error.HTTPError as exc:
            detail = _ntfy_error(getattr(exc, "body_text", "")) or (
                "redirect (not followed)" if 300 <= exc.code < 400 else "")
            text = f"HTTP {exc.code}" + (f": {detail}" if detail else "")
            _failed(host, text)
            return False, text
        except (urllib.error.URLError, OSError) as exc:
            text = f"cannot reach {host}: {getattr(exc, 'reason', exc)}"
            _failed(host, text)
            return False, text
        _succeeded()
        return True, f"sent to {host} (HTTP {code})"
    except Exception as exc:  # never raise into the caller
        logger.exception("ntfy send failed")
        return False, f"send failed: {type(exc).__name__}: {exc}"


def _failed(host: str, detail: str) -> None:
    global _fail_since, _fail_detail, _fail_host
    logger.warning("ntfy send to %s failed: %s", host, detail)
    with _lock:
        if _fail_since is None:
            _fail_since = datetime.utcnow()
        _fail_detail, _fail_host = detail, host


def _succeeded() -> None:
    global _fail_since, _fail_detail, _fail_host
    with _lock:
        _fail_since = _fail_detail = _fail_host = None


def problem() -> str | None:
    """'cannot send to ntfy …' while the last send failed (banner, never itself sent)."""
    with _lock:
        if _fail_since is None:
            return None
        return (f"cannot send critical alerts to the ntfy server {_fail_host} since "
                f"{_fail_since:%Y-%m-%d %H:%M} UTC ({_fail_detail}). They are retried every minute; "
                "check the topic URL and token on the Settings page (Send Test).")


def test_send(app) -> dict:
    """Settings 'Send Test' button."""
    from app.__version__ import __version__
    ok, detail = send(app, "321Backup test notification",
                      f"Test from 321Backup {__version__}. Critical backup alerts (failed or stale "
                      "backups, write errors, corrupt copies, failing SSDs, drives not rotated off-site) "
                      "will arrive on this topic.", priority_of(app), "white_check_mark")
    return {"ok": ok, "message": detail}


# ── One-off ERROR events (events.event) ──────────────────────────────────

def notify_event(level: str, code: str, line: str) -> None:
    """Queue an ERROR event of EVENT_CODES for sending. Never blocks or raises: the
    caller may hold the database write lock."""
    global _thread
    try:
        if level != "ERROR" or code not in EVENT_CODES or not configured(_app):
            return
        try:
            _queue.put_nowait((code, line))
        except queue.Full:
            return
        with _lock:
            if _thread is None or not _thread.is_alive():
                _thread = threading.Thread(target=_sender, daemon=True, name="ntfy-events")
                _thread.start()
    except Exception:
        pass


def _sender() -> None:
    while True:
        try:
            code, line = _queue.get(timeout=60)
        except queue.Empty:
            return
        app = _app
        if app is not None:
            send(app, f"321Backup error: {code.replace('_', ' ').lower()}", line,
                 priority_of(app), "rotating_light")


# ── Lasting problems (scheduler, every minute) ───────────────────────────

_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(h|hours?|days?|minutes?|weeks?)\b")
_MORE_RE = re.compile(r"\+\d+\b")


def problem_key(text: str) -> str:
    """The problem without the dates and durations that change while it lasts."""
    s = _DATE_RE.sub("<date>", text or "")
    s = _DURATION_RE.sub(lambda m: "<n> " + m.group(1).rstrip("s"), s)
    return _MORE_RE.sub("+<n>", s).strip()


def current_problems(app) -> dict[str, Problem]:
    """{key: Problem} of everything that should be on someone's phone right now."""
    from app.services import alerts, kuma
    out: dict[str, Problem] = {}
    try:
        problems, _notes = kuma.core_problems(app)
    except Exception as exc:
        logger.exception("ntfy: health check failed")
        problems = [f"health check incomplete ({type(exc).__name__})"]
    found = []
    try:
        found = [a for a in alerts.collect(app) if a.down or a.notify]
    except Exception as exc:
        logger.exception("ntfy: alerts failed")
        problems.append(f"alert check incomplete ({type(exc).__name__})")
    for p in problems:
        out.setdefault(problem_key(p), Problem(problem_key(p), p,
                                              f"{p[:1].upper()}{p[1:]}. See the 321Backup dashboard."))
    for a in found:
        k = problem_key(a.short)
        out[k] = Problem(k, a.short, a.message)       # the alert's text says what to do
    return out


def _load_state() -> dict:
    from app import db
    from app.models import AppSetting
    row = db.session.get(AppSetting, STATE_KEY)
    try:
        data = json.loads(row.value) if row is not None and row.value else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _save_state(state: dict) -> None:
    from app import db
    from app.models import AppSetting
    row = db.session.get(AppSetting, STATE_KEY)
    if row is None:
        row = AppSetting(key=STATE_KEY, value_type="string", label=STATE_KEY, description="",
                         group_name="internal", sensitive=False)
        db.session.add(row)
    row.value = json.dumps(state, sort_keys=True)
    db.session.commit()


def _parse(ts) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None


def check(app, now: datetime | None = None) -> dict:
    """Send what is new, due again or resolved. Returns counts (tests, log). Needs an
    app context. Never raises."""
    try:
        return _check(app, now or datetime.utcnow())
    except Exception:
        logger.exception("ntfy check failed")
        try:
            from app import db
            db.session.rollback()
        except Exception:
            pass
        return {"sent": 0, "resolved": 0, "failed": 0}


def _check(app, now: datetime) -> dict:
    counts = {"sent": 0, "resolved": 0, "failed": 0}
    state = _load_state()
    if not configured(app):
        with _lock:
            _seen.clear()
            _gone.clear()
        if state:
            _save_state({})            # turned off: nothing to resolve later
        return counts
    current = current_problems(app)
    try:
        repeat_h = max(0, int(app.config.get("NTFY_REPEAT_HOURS", 24)))
    except (TypeError, ValueError):
        repeat_h = 24

    due: list[tuple[Problem, bool]] = []          # (problem, is_reminder)
    resolved: list[str] = []
    with _lock:
        for k, p in current.items():
            _gone.pop(k, None)
            if k in state:
                sent = _parse(state[k].get("sent"))
                if repeat_h and (sent is None or now - sent >= timedelta(hours=repeat_h)):
                    due.append((p, True))
                continue
            _seen[k] = _seen.get(k, 0) + 1
            if _seen[k] >= CONFIRM_CHECKS:
                due.append((p, False))
        for k in list(_seen):
            if k not in current:
                del _seen[k]
        for k in list(state):
            if k not in current:
                _gone[k] = _gone.get(k, 0) + 1
                if _gone[k] >= CONFIRM_CHECKS:
                    resolved.append(k)

    changed = False
    prio = priority_of(app)
    single, rest = due[:MAX_PER_CHECK], due[MAX_PER_CHECK:]
    if rest:                                   # a burst: the first few, then one summary
        single, rest = due[:MAX_PER_CHECK - 1], due[MAX_PER_CHECK - 1:]
    for p, reminder in single:
        title = ("Still: " if reminder else "") + p.title
        ok, _ = send(app, title, p.message, prio, "warning" if reminder else "rotating_light")
        if ok:
            state[p.key] = {"title": p.title, "sent": now.isoformat(),
                            "first": state.get(p.key, {}).get("first") or now.isoformat()}
            with _lock:
                _seen.pop(p.key, None)
            counts["sent"] += 1
            changed = True
        else:
            counts["failed"] += 1
    if rest:
        body = "\n".join(f"• {p.title}" for p, _ in rest)
        ok, _ = send(app, f"{len(rest)} more 321Backup problems", body, prio, "rotating_light")
        if ok:
            for p, _r in rest:
                state[p.key] = {"title": p.title, "sent": now.isoformat(),
                                "first": state.get(p.key, {}).get("first") or now.isoformat()}
                with _lock:
                    _seen.pop(p.key, None)
            counts["sent"] += len(rest)
            changed = True
        else:
            counts["failed"] += len(rest)

    send_resolved = bool(app.config.get("NTFY_SEND_RESOLVED", True))
    for k in resolved:
        entry = state.get(k) or {}
        if send_resolved:
            first = _parse(entry.get("first"))
            since = f" (open since {first:%Y-%m-%d %H:%M} UTC)" if first else ""
            ok, _ = send(app, f"Resolved: {entry.get('title') or k}",
                         f"No longer a problem{since}: {entry.get('title') or k}.",
                         priority_of(app, "resolved"), "white_check_mark")
            if not ok:
                counts["failed"] += 1
                continue
        state.pop(k, None)
        with _lock:
            _gone.pop(k, None)
        counts["resolved"] += 1
        changed = True

    if changed:
        _save_state(state)
    if counts["sent"] or counts["resolved"]:
        logger.info("ntfy: %d problem message(s), %d resolved", counts["sent"], counts["resolved"])
    return counts
