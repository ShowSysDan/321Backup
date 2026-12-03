"""
Drive encryption keys (LUKS2): the policy above the backend's mechanism.

Every encrypted drive should carry exactly two kinds of keys that 321Backup manages:

* **headset's key** (role "headset"): 64 random bytes in /etc/321backup/keys/headset.key,
  root-only. It unlocks the drive for every copy, verify and restore. It can be replaced
  ("rotate"); the previous one is kept until every drive has the new one.
* **the recovery passphrase** (role "recovery"): one passphrase, shared by every drive,
  that a person keeps on paper. It opens any drive on any Linux computer without headset.
  It is also stored root-only on headset, so a drive that was offsite when it changed gets
  the new one as soon as it comes back.

People can add **personal keys** (role "extra") to one drive; they are shown once.

Nothing in this module ever sees headset's key or the stored recovery passphrase: the
helper reads them as root. The only secrets that pass through here are a passphrase the
app has just generated (shown once, then forgotten) or one a person typed to test. They
are never logged, written to the database or put into an event.

A key check ("sync_keys") runs whenever an encrypted drive comes into the dock, before
its copy: it adds what is missing (headset's current key, the current recovery
passphrase), removes the slots of keys that were replaced, refreshes the header backup
and records what it found in Drive.key_state (slot numbers, roles, ids: no secrets).
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import string
import threading
import time
from datetime import datetime

from app import db
from app.models import Drive
from app.services.drives import get_backend
from app.services.drives.base import DriveBackend, DriveError

logger = logging.getLogger(__name__)

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I: easy to copy by hand
GROUPS, GROUP_LEN = 6, 4                          # 6 × 4 × 5 bits = 120 bits
PENDING_SECONDS = 15 * 60
STATUS_CACHE_SECONDS = 20
UNAVAILABLE_CACHE_SECONDS = 5          # a failed read, for page loads only (fresh reads ask again)
MAX_LABEL = 40
# What the helper accepts in a slot label (its _LABEL_RE is ASCII only).
LABEL_CHARS = frozenset(string.ascii_letters + string.digits + " ._()-")

# crypt_pending values. ENCRYPT_REQUESTED: "encrypt when back in the dock" on a drive that
# is away; nothing has been written yet, so (unlike ENCRYPT and REKEY) it can be cancelled
# and nothing depends on headset's key because of it.
ENCRYPT, REKEY, ENCRYPT_REQUESTED = "encrypt", "rekey", "encrypt_req"

_lock = threading.Lock()
_pending: dict[str, dict] = {}      # token → {"pass", "kind", "drive_id", "label", "expires"}
_status_cache: tuple[float, dict] | None = None


# ── passphrases ──────────────────────────────────────────────────────────

def new_passphrase() -> str:
    """XXXX-XXXX-XXXX-XXXX-XXXX-XXXX from a 32-letter alphabet (120 bits)."""
    return "-".join("".join(secrets.choice(ALPHABET) for _ in range(GROUP_LEN)) for _ in range(GROUPS))


def normalize(passphrase: str) -> str:
    """What a person typed → canonical form when it is a 321Backup passphrase (upper case,
    spaces dropped, dashes added). Anything else (a key set outside 321Backup) is kept as
    typed, apart from surrounding whitespace."""
    if not isinstance(passphrase, str):
        return ""
    raw = "".join(ch for ch in passphrase.upper() if ch.isalnum())
    if len(raw) == GROUPS * GROUP_LEN and all(c in ALPHABET for c in raw) \
            and all(ch.isalnum() or ch in " -" for ch in (passphrase or "").strip()):
        return "-".join(raw[i:i + GROUP_LEN] for i in range(0, len(raw), GROUP_LEN))
    return (passphrase or "").strip()


def valid_passphrase(passphrase: str) -> bool:
    parts = (passphrase or "").split("-")
    return len(parts) == GROUPS and all(len(p) == GROUP_LEN and all(c in ALPHABET for c in p) for p in parts)


def recovery_id(passphrase: str) -> str:
    """A stable, non-secret name for a recovery passphrase (the same paper passphrase
    always gets the same id, so adopting it again matches the drives' slots)."""
    return "r" + hashlib.sha256(passphrase.encode()).hexdigest()[:10]


def _new_tag() -> str:
    return "k" + secrets.token_hex(5)


def _clean_label(label: str) -> str:
    if not isinstance(label, str):
        return ""
    out = "".join(ch for ch in label if ch in LABEL_CHARS).strip()
    return out[:MAX_LABEL]


def label_problem(label) -> str | None:
    """Why ``label`` cannot be a slot label (None when it can). Punctuation the helper
    refuses is dropped by _clean_label, but letters outside A-Z are reported, not dropped
    ('Jörg' must not silently become 'Jrg')."""
    if not isinstance(label, str):
        return "give the key a name (who or what it is for)"
    bad = sorted({ch for ch in label if ch.isalnum() and ch not in LABEL_CHARS})
    if bad:
        return ("a key name can only use the letters A-Z, digits, spaces and . _ ( ) -; not "
                + " ".join(bad[:5]))
    if not _clean_label(label):
        return "give the key a name (who or what it is for)"
    return None


def _token(token) -> str:
    return token if isinstance(token, str) else ""


# ── one-time pending secrets (generated, shown once, confirmed) ───────────

def _gc() -> None:
    now = time.monotonic()
    for t in [t for t, v in _pending.items() if v["expires"] < now]:
        del _pending[t]


def stage(kind: str, passphrase: str, **extra) -> str:
    """Keep a freshly generated passphrase in memory until it is confirmed (15 min)."""
    token = secrets.token_urlsafe(18)
    with _lock:
        _gc()
        # Only one pending passphrase per purpose: a new one replaces the old one.
        for t in [t for t, v in _pending.items() if v["kind"] == kind and v.get("drive_id") == extra.get("drive_id")]:
            del _pending[t]
        _pending[token] = {"pass": passphrase, "kind": kind, "expires": time.monotonic() + PENDING_SECONDS, **extra}
    return token


def peek(token: str, kind: str) -> dict | None:
    """The staged item for ``token`` without consuming it (no secret checks)."""
    with _lock:
        _gc()
        item = _pending.get(_token(token))
        return dict(item) if item is not None and item["kind"] == kind else None


def take(token: str, kind: str, last_group: str) -> dict:
    """The staged passphrase for ``token`` when ``last_group`` is its last group (it is
    forgotten either way once confirmed). Raises ValueError otherwise."""
    with _lock:
        _gc()
        token = _token(token)
        item = _pending.get(token)
        if item is None or item["kind"] != kind:
            raise ValueError("this passphrase has expired or was replaced; generate a new one")
        lg = last_group if isinstance(last_group, str) else ""
        if lg.strip().upper() != item["pass"].rsplit("-", 1)[-1]:
            raise ValueError("that is not the last group of the passphrase; check what you wrote down")
        del _pending[token]
        return item


def put_back(token: str, item: dict) -> None:
    """Stage a taken passphrase again after the step that used it failed (helper busy, a
    timeout): the person has just written it down, so a retry of the confirm must still
    work. Not when it has expired or a newer one for the same purpose was generated."""
    with _lock:
        _gc()
        if item.get("expires", 0) < time.monotonic():
            return
        if any(v["kind"] == item["kind"] and v.get("drive_id") == item.get("drive_id") for v in _pending.values()):
            return
        _pending[_token(token)] = item


def discard(token: str) -> None:
    with _lock:
        _pending.pop(_token(token), None)


# ── key store ────────────────────────────────────────────────────────────

def keystore(app, fresh: bool = False) -> dict:
    """Backend keystore status (ids and dates only), cached for a few seconds.

    When the helper could not be asked (busy with a long fsck or init, a timeout), the
    result has "unavailable": True. That is NOT "no keys set up": callers that act on the
    ids must check it (see available()). Such a result is kept only briefly
    (UNAVAILABLE_CACHE_SECONDS) and only for non-fresh reads, so page loads during a long
    fsck do not each block a web thread on the helper's lock, while decisions (fresh=True)
    always ask again."""
    global _status_cache
    now = time.monotonic()
    if not fresh and _status_cache:
        ttl = UNAVAILABLE_CACHE_SECONDS if _status_cache[1].get("unavailable") else STATUS_CACHE_SECONDS
        if now - _status_cache[0] < ttl:
            return dict(_status_cache[1])
    backend = get_backend(app)
    try:
        st = backend.keystore_status()
    except DriveError as exc:
        if type(backend).keystore_status is DriveBackend.keystore_status:
            # A backend without encryption: a lasting "no", not a failure to ask.
            return {"cryptsetup": "", "headset": None, "prev": None, "recovery": None, "problem": str(exc)}
        st = {"cryptsetup": "", "headset": None, "prev": None, "recovery": None, "problem": str(exc),
              "unavailable": True}
        _status_cache = (now, st)
        return dict(st)
    _status_cache = (now, st)
    return dict(st)


class KeyStoreUnavailable(DriveError):
    """The key store could not be read just now (helper busy, timeout): unknown, not "no keys"."""


def available(st: dict) -> dict:
    """``st`` when the key store could be read; raises KeyStoreUnavailable otherwise."""
    if st.get("unavailable"):
        raise KeyStoreUnavailable(f"the key store could not be read ({st.get('problem')}); try again in a minute")
    return st


def forget_cache() -> None:
    global _status_cache
    _status_cache = None


def ready(app, fresh: bool = False) -> bool:
    """New drives can be encrypted: headset's key and a recovery passphrase are stored.
    Raises DriveError when the key store could not be read (unknown is not "no")."""
    st = available(keystore(app, fresh=fresh))
    return bool(st.get("headset") and st.get("recovery"))


def _id(st: dict, which: str) -> str | None:
    info = st.get(which) or None
    return (info or {}).get("id") or None


# ── per-drive key state ──────────────────────────────────────────────────

def _state(drive) -> dict | None:
    if not drive.key_state:
        return None
    try:
        data = json.loads(drive.key_state)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def describe(dump: dict, st: dict) -> dict:
    """luks_dump + keystore → what each slot is ({slot, role, tag, label, created, status})."""
    hid, pid, rid = _id(st, "headset"), _id(st, "prev"), _id(st, "recovery")
    by_slot = {}
    for t in (dump.get("tokens") or {}).values():
        for s in t.get("keyslots") or []:
            by_slot[int(s)] = t
    slots = []
    for s in dump.get("keyslots") or []:
        t = by_slot.get(s) or {}
        role, tag = t.get("role"), t.get("tag")
        if role == "headset":
            status = "current" if tag == hid else ("previous" if tag and tag == pid else "old")
        elif role == "recovery":
            status = "current" if tag == rid else "old"
        elif role == "extra":
            status = "personal"
        else:
            status = "unknown"
        slots.append({"slot": s, "role": role or "unknown", "tag": tag, "label": t.get("label") or "",
                      "created": t.get("created"), "status": status})
    return {"slots": slots, "reencrypt": bool(dump.get("reencrypt")), "uuid": dump.get("uuid")}


def summarize(drive, st: dict | None = None) -> dict:
    """{"state": off|pending|unchecked|ok|update|problem, "text": ..., "slots": [...]} for the UI."""
    data = _state(drive) or {}
    slots = data.get("slots") or []
    if drive.crypt_pending == ENCRYPT_REQUESTED:
        return {"state": "scheduled", "text": "encryption scheduled for when it is next in the dock",
                "slots": [], "error": drive.crypt_error}
    if drive.crypt_pending:
        what = "encryption" if drive.crypt_pending == ENCRYPT else "new master key"
        return {"state": "pending", "text": f"{what} not finished" + ("" if drive.present else " (resumes on insert)")
                + ": only headset's key opens it until then",
                "slots": slots, "error": drive.crypt_error}
    if not drive.encrypted:
        return {"state": "off", "text": "not encrypted", "slots": [], "error": drive.crypt_error}
    if not data:
        return {"state": "unchecked", "text": "keys not checked yet", "slots": [], "error": drive.crypt_error}
    if drive.crypt_error:
        return {"state": "problem", "text": drive.crypt_error, "slots": slots, "error": drive.crypt_error}
    st = st if st is not None else {}
    hid, rid = _id(st, "headset"), _id(st, "recovery")
    has_h = any(s["role"] == "headset" and s["tag"] == hid for s in slots) if hid else True
    has_r = any(s["role"] == "recovery" and s["tag"] == rid for s in slots) if rid else True
    stale = [s for s in slots if (s["role"] == "headset" and s["tag"] != hid)
             or (s["role"] == "recovery" and rid and s["tag"] != rid)]
    if has_h and has_r and not stale:
        n = sum(1 for s in slots if s["role"] == "extra")
        return {"state": "ok", "text": "keys up to date" + (f", {n} personal key{'s' if n != 1 else ''}" if n else ""),
                "slots": slots, "error": None}
    missing = [w for w, ok in (("headset's current key", has_h), ("the current recovery passphrase", has_r)) if not ok]
    text = ("needs " + " and ".join(missing)) if missing else "old keys still on it"
    return {"state": "update", "text": text + ("" if drive.present else " (updated on insert)"),
            "slots": slots, "error": None}


def record_state(app, drive, dev, dump: dict | None = None, st: dict | None = None,
                 backed_up: bool = True) -> dict:
    """Read the drive's key slots and store what they are (no secrets)."""
    backend = get_backend(app)
    dump = dump or backend.luks_dump(dev)
    # Slot statuses ("current", "old") come from the key store's ids: never record them
    # from a key store that could not be read.
    st = available(st or keystore(app, fresh=True))
    desc = describe(dump, st)
    drive.key_state = json.dumps(desc)
    drive.key_checked_at = datetime.utcnow()
    # Every helper verb that changes slots (init, luks-add/kill, encrypt, reencrypt) also
    # refreshes the header backup, and sync_keys makes one explicitly.
    if backed_up:
        drive.header_backup_at = drive.key_checked_at
    drive.encrypted = True
    db.session.commit()
    return desc


def _set(drive_id: int, **cols) -> None:
    d = db.session.get(Drive, drive_id)
    if d is None:
        return
    for k, v in cols.items():
        setattr(d, k, v)
    db.session.commit()


# ── the key check ────────────────────────────────────────────────────────

def sync_keys(app, drive, dev, log=None) -> dict:
    """Bring one encrypted drive's keys up to date. Never leaves the drive without a slot
    that headset's key or the recovery passphrase opens (the helper refuses that too).
    Returns {"added": [...], "removed": [...], "slots": [...]}."""
    from app.services.events import event
    log = log or (lambda m: logger.info("%s", m))
    backend = get_backend(app)
    st = available(keystore(app, fresh=True))
    hid, pid, rid = _id(st, "headset"), _id(st, "prev"), _id(st, "recovery")
    if not hid:
        raise DriveError("there is no headset key (Keys page)")
    dump = backend.luks_dump(dev)
    if dump.get("reencrypt"):
        raise DriveError(f"{drive.name}: an encryption or re-key has not finished; it must be resumed first")
    added, removed = [], []

    hs = backend.luks_test(dev, "headset")
    if hs is None:
        for auth in ("prev", "recovery"):
            if not _id(st, auth):
                continue
            if backend.luks_test(dev, auth) is None:
                continue
            hs = backend.luks_add(dev, auth, "headset", "headset", hid)
            added.append(f"headset's current key (slot {hs}, authorised by the {'previous headset key' if auth == 'prev' else 'recovery passphrase'})")
            log(f"added headset's current key to {drive.name} as slot {hs}")
            break
        if hs is None:
            raise DriveError(f"none of the keys stored on headset opens {drive.name}. Open it with a personal key "
                             "or an old recovery passphrase on another computer, or erase it")
    dump = backend.luks_dump(dev)
    desc = describe(dump, st)
    _retag(backend, dev, desc, hs, "headset", hid)

    rs = None
    if rid:
        rs = backend.luks_test(dev, "recovery")
        if rs is None:
            rs = backend.luks_add(dev, "headset", "recovery", "recovery", rid)
            added.append(f"the current recovery passphrase (slot {rs})")
            log(f"added the current recovery passphrase to {drive.name} as slot {rs}")
        else:
            _retag(backend, dev, desc, rs, "recovery", rid)

    # Remove slots of replaced keys: an old headset key (once headset's current key is
    # on the drive) and old recovery passphrases (once the current one is on it).
    dump = backend.luks_dump(dev)
    desc = describe(dump, st)
    for s in desc["slots"]:
        if s["slot"] in (hs, rs):
            continue
        old_h = s["role"] == "headset" and s["tag"] != hid
        old_r = s["role"] == "recovery" and rid and s["tag"] != rid
        if old_h or old_r:
            backend.luks_kill(dev, s["slot"])
            what = "an old headset key" if old_h else "an old recovery passphrase"
            removed.append(f"{what} (slot {s['slot']})")
            log(f"removed {what} from {drive.name} (slot {s['slot']})")
    backed_up = True
    try:
        backend.header_backup(dev)
    except DriveError as exc:
        backed_up = False
        log(f"header backup of {drive.name} failed: {exc}")
    desc = record_state(app, drive, dev, st=st, backed_up=backed_up)
    drive.crypt_error = None
    db.session.commit()
    if added or removed:
        event("INFO", "DRIVE_KEYS_UPDATED",
              f"keys of {drive.name} updated: " + "; ".join([f"added {a}" for a in added] +
                                                             [f"removed {r}" for r in removed]),
              drive=drive.name)
    return {"added": added, "removed": removed, "slots": desc["slots"]}


def _retag(backend, dev, desc, slot, role, tag) -> None:
    cur = next((s for s in desc["slots"] if s["slot"] == slot), None)
    if cur is None or cur["role"] != role or cur["tag"] != tag:
        backend.luks_retag(dev, slot, role, tag)


# ── job handlers ─────────────────────────────────────────────────────────

def _load(ctx, drive_id):
    from app.services.jobs import JobSkipped
    drive = db.session.get(Drive, int(drive_id))
    if drive is None:
        raise ValueError(f"drive {drive_id} does not exist")
    if not drive.present:
        raise JobSkipped(f"{drive.name} is not in the dock")
    return drive


# ── progress of encrypt / re-key ─────────────────────────────────────────

PROGRESS_READ_SECONDS = 5          # how often the helper's progress file is read
PROGRESS_LOG_SECONDS = 600         # a progress line in the job log at most this often
_PHASES = {"check": "checking the filesystem before shrinking it",
           "shrink": "shrinking the filesystem by 32 MiB to make room for the encryption header",
           "keys": "adding the keys and saving a header backup"}


def fmt_duration_short(seconds) -> str:
    s = max(0, int(seconds or 0))
    h, m = divmod(s // 60, 60)
    if h:
        return f"{h} h {m:02d} min"
    if m:
        return f"{m} min"
    return "under a minute"


def progress_text(p: dict) -> str:
    """'35% · 175 of 500 GB · 98 MB/s · about 1 h 10 min left' (or the phase)."""
    if p.get("phase") != "crypt":
        return _PHASES.get(p.get("phase"), p.get("phase") or "starting")
    done, total = p["done_bytes"], p["total_bytes"]
    parts = [f"{done * 100 // total}%", f"{done / 1e9:.0f} of {total / 1e9:.0f} GB"]
    if p.get("speed"):
        parts.append(f"{p['speed'] / 1e6:.0f} MB/s")
    if p.get("eta_s") is not None and done < total:
        parts.append(f"about {fmt_duration_short(p['eta_s'])} left")
    return " · ".join(parts)


class _CryptProgress:
    """Polled with the cancel check (every few seconds) while the helper encrypts or
    re-keys: reads its progress, moves the job's progress bar, keeps a live status line
    and writes a log line now and then. Never raises (it must not stop the encryption)."""

    def __init__(self, ctx, backend, dev, what: str):
        self.ctx, self.backend, self.dev, self.what = ctx, backend, dev, what
        self.read_at = 0.0
        self.logged_at = time.monotonic()
        self.started = time.time()
        self.phase = None

    def __call__(self) -> bool:
        try:
            if not self.ctx.cancel_requested():
                self.tick()
            return self.ctx.cancel_requested()
        except Exception:
            logger.exception("encryption progress / cancel check failed")
            return False

    def tick(self) -> None:
        now = time.monotonic()
        if now - self.read_at < PROGRESS_READ_SECONDS:
            return
        self.read_at = now
        try:
            p = self.backend.crypt_progress(self.dev)
        except Exception:
            logger.exception("reading the encryption progress failed")
            return
        if not p or (p.get("mtime") is not None and p["mtime"] < self.started - 2):
            return          # nothing yet, or the file of an earlier run (not restarted yet)
        text = progress_text(p)
        if p["phase"] == "crypt":
            # The bar keeps 1% for adding the keys afterwards.
            self.ctx.progress(min(99, p["done_bytes"] * 100 // p["total_bytes"]))
        self.ctx.status(f"{self.what}: {text}")
        if p["phase"] != self.phase or now - self.logged_at >= PROGRESS_LOG_SECONDS:
            self.phase = p["phase"]
            self.logged_at = now
            self.ctx.info(f"{self.what}: {text}")


def _fail(drive, exc) -> None:
    from app.services.events import event
    msg = str(exc)[:1000]
    _set(drive.id, crypt_error=msg)
    event("ERROR", "DRIVE_KEYS_PROBLEM", f"{drive.name}: {msg}", drive=drive.name)


def _cancelled(ctx, drive, exc) -> bool:
    """After a DriveError from encrypt / reencrypt: when the job was cancelled, record
    "cancelled" (not an error event) and raise JobCancelled. crypt_pending stays when the
    operation had started: it is unfinished on disk and resumes when started again."""
    from app.services.jobs import JobCancelled
    try:
        cancelled = ctx.cancel_requested()
    except Exception:
        cancelled = False
    if not cancelled:
        return False
    _set(drive.id, crypt_error="cancelled")
    _clear_if_not_started(ctx.app, drive)
    raise JobCancelled(f"cancelled; {drive.name} resumes it when it is started again or next docked") from exc


def _clear_if_not_started(app, drive) -> None:
    """After a failed encrypt / re-key: when the drive shows no unfinished operation
    (it failed before anything was written: helper busy, e2fsck, wrong slot), clear
    crypt_pending so the drive is used normally again. The error stays in crypt_error."""
    from app.services import drive_manager
    try:
        dev = drive_manager.device_of(app, drive)
        if dev is None:
            return                              # pulled: it resumes on insert
        settled = _settled(app, dev)
    except DriveError:
        return
    if settled:
        _set(drive.id, crypt_pending=None)


def _settled(app, dev) -> bool:
    """Nothing is unfinished on the SSD: it is not encrypted, or it is LUKS with no
    re-encryption in progress AND the recovery passphrase opens it. An encryption or
    re-key that finished on disk but whose last step (adding the recovery passphrase
    again) did not run looks "not started" in the dump; only the recovery test tells."""
    if not dev.encrypted:
        return True
    backend = get_backend(app)
    if backend.luks_dump(dev).get("reencrypt"):
        return False
    return backend.luks_test(dev, "recovery") is not None


def run_key_sync(ctx, drive_id) -> str:
    """Job: check and update the keys of one encrypted drive (also resumes nothing)."""
    from app.services import drive_manager
    drive = _load(ctx, drive_id)
    with drive_manager.exclusive(ctx.app, drive) as dev:
        if not dev.encrypted:
            drive.encrypted = False
            db.session.commit()
            return f"{drive.name} is not encrypted"
        ctx.info(f"checking the key slots of {drive.name}")
        try:
            res = sync_keys(ctx.app, drive, dev, log=ctx.info)
        except KeyStoreUnavailable as exc:
            # Nothing is wrong with the drive: the helper was busy. Checked again on the
            # next insert or key change (or "Check keys" on its page).
            from app.services.jobs import JobSkipped
            raise JobSkipped(f"{drive.name}: keys not checked: {exc}") from exc
        except DriveError as exc:
            _fail(drive, exc)
            raise
    parts = [f"added {a}" for a in res["added"]] + [f"removed {r}" for r in res["removed"]]
    return f"{drive.name}: " + ("; ".join(parts) if parts else "keys up to date")


def run_encrypt(ctx, drive_id) -> str:
    """Job: encrypt a drive in place (or resume an interrupted encryption)."""
    from app.services import drive_manager
    from app.services.events import event
    drive = _load(ctx, drive_id)
    if not ready(ctx.app):
        raise DriveError("set a recovery passphrase on the Keys page first")
    _set(drive.id, crypt_pending=ENCRYPT)
    with drive_manager.exclusive(ctx.app, drive) as dev:
        ctx.info(f"encrypting {drive.name} in place ({dev.fs_device}); this reads and rewrites the whole SSD. "
                 "If it is interrupted (power, unplugged), it resumes when the drive is back")
        backend = get_backend(ctx.app)
        if drive.dirty_since is not None and not dev.encrypted:
            ctx.info("the drive was not cleanly unmounted last time: the helper checks it (e2fsck) first")
        try:
            out = backend.encrypt(dev, cancel=_CryptProgress(ctx, backend, dev, "encrypting"))
        except DriveError as exc:
            _cancelled(ctx, drive, exc)
            _fail(drive, exc)
            _clear_if_not_started(ctx.app, drive)
            raise
        db.session.expire_all()
        drive = db.session.get(Drive, drive.id)
        drive.crypt_pending = None
        drive.encrypted = True
        drive.master_key_at = drive.master_key_at if out == "already encrypted" else datetime.utcnow()
        drive.header_backup_at = datetime.utcnow()
        drive.dirty_since = None
        db.session.commit()
        dev = drive_manager.device_of(ctx.app, drive) or dev
        sync_keys(ctx.app, drive, dev, log=ctx.info)
    if out != "already encrypted":
        event("INFO", "DRIVE_ENCRYPTED", f"{drive.name} is encrypted (headset's key + the recovery passphrase)",
              drive=drive.name)
    return f"{drive.name}: {out}"


def run_rekey(ctx, drive_id) -> str:
    """Job: new master key in place (or resume). Every key except headset's is removed,
    then the recovery passphrase is added again; personal keys are gone."""
    from app.services import drive_manager
    from app.services.events import event
    drive = _load(ctx, drive_id)
    if not ready(ctx.app):
        raise DriveError("both headset's key and a recovery passphrase must be stored")
    backend = get_backend(ctx.app)
    with drive_manager.exclusive(ctx.app, drive) as dev:
        if not dev.encrypted:
            raise DriveError(f"{drive.name} is not encrypted")
        dump = backend.luks_dump(dev)
        if dump.get("reencrypt"):
            slot = 0
            ctx.info(f"resuming the new master key of {drive.name}")
        else:
            # Headset's current key must open it first (adds it through prev/recovery).
            sync_keys(ctx.app, drive, dev, log=ctx.info)
            slot = backend.luks_test(dev, "headset")
            if slot is None:
                raise DriveError(f"headset's key does not open {drive.name}")
            extra = [s for s in describe(backend.luks_dump(dev), keystore(ctx.app))["slots"]
                     if s["role"] not in ("headset", "recovery")]
            if extra:
                ctx.warn(f"{len(extra)} personal or unknown key(s) are removed by the new master key")
        _set(drive.id, crypt_pending=REKEY)
        ctx.info(f"new master key for {drive.name}: every block is decrypted and encrypted again; "
                 "an interruption resumes when the drive is back")
        try:
            out = backend.reencrypt(dev, slot, cancel=_CryptProgress(ctx, backend, dev, "new master key"))
        except DriveError as exc:
            _cancelled(ctx, drive, exc)
            _fail(drive, exc)
            _clear_if_not_started(ctx.app, drive)
            raise
        db.session.expire_all()
        drive = db.session.get(Drive, drive.id)
        drive.crypt_pending = None
        drive.master_key_at = datetime.utcnow()
        db.session.commit()
        sync_keys(ctx.app, drive, drive_manager.device_of(ctx.app, drive) or dev, log=ctx.info)
    event("WARNING", "DRIVE_REKEYED", f"{drive.name} has a new master key; personal keys were removed",
          drive=drive.name)
    return f"{drive.name}: {out}"


def run_erase(ctx, drive_id) -> str:
    """Job: crypto-erase. Destroys every key slot; the drive's backups are gone for good."""
    from app.services import drive_manager
    from app.services.events import event
    drive = _load(ctx, drive_id)
    backend = get_backend(ctx.app)
    with drive_manager.exclusive(ctx.app, drive) as dev:
        if not dev.encrypted:
            raise DriveError(f"{drive.name} is not encrypted; erase it by initializing it again")
        ctx.warn(f"destroying every key of {drive.name}: its backups can never be read again")
        out = backend.crypto_erase(dev, dev.fs_uuid or "")
        db.session.expire_all()
        drive = db.session.get(Drive, drive.id)
        when = f"{datetime.utcnow():%Y-%m-%d}"
        for n in drive.nights:
            n.status = "missing"
            n.detail = f"drive crypto-erased on {when}"
        drive.fs_uuid = None
        drive.encrypted = None
        drive.key_state = None
        drive.crypt_pending = None
        drive.crypt_error = None
        drive.present = False
        drive.notes = ((drive.notes or "") + f"\nCrypto-erased on {when}.").strip()[:2000]
        db.session.commit()
    event("WARNING", "DRIVE_CRYPTO_ERASED",
          f"{drive.name} was crypto-erased: its key slots are destroyed and its backups cannot be read. "
          "Initialize the SSD to use it again", drive=drive.name)
    return f"{drive.name}: {out}"


# ── queueing ─────────────────────────────────────────────────────────────

def queue_on_insert(app, drive) -> list[int]:
    """Before the insert sync: resume an unfinished encryption / re-key, or check keys."""
    from app.services import jobs
    out = []
    if drive.crypt_pending in (ENCRYPT, ENCRYPT_REQUESTED):
        out.append(jobs.submit("encrypt", "drive_keys.run_encrypt", drive_id=drive.id,
                               params={"drive_id": drive.id}, trigger="insert", dedupe="queued").id)
    elif drive.crypt_pending == REKEY:
        out.append(jobs.submit("rekey", "drive_keys.run_rekey", drive_id=drive.id,
                               params={"drive_id": drive.id}, trigger="insert", dedupe="queued").id)
    elif drive.encrypted:
        out.append(jobs.submit("keys", "drive_keys.run_key_sync", drive_id=drive.id,
                               params={"drive_id": drive.id}, trigger="insert", dedupe="queued").id)
    return out


def queue_key_sync_all(app, trigger: str = "manual") -> list[int]:
    """A key changed: check every encrypted drive in the dock now (the others on insert)."""
    from app.services import jobs
    out = []
    for d in Drive.query.filter(Drive.present.is_(True), Drive.encrypted.is_(True)).all():
        out.append(jobs.submit("keys", "drive_keys.run_key_sync", drive_id=d.id,
                               params={"drive_id": d.id}, trigger=trigger, dedupe="queued").id)
    return out


def outstanding_prev(app) -> list[Drive]:
    """Encrypted drives not yet known to carry headset's current key (they may need the
    previous one, so it must not be forgotten yet)."""
    st = keystore(app)
    hid = _id(st, "headset")
    out = []
    for d in Drive.query.filter(Drive.fs_uuid.isnot(None)).all():
        if d.crypt_pending and d.crypt_pending != ENCRYPT_REQUESTED:
            out.append(d)          # mid encryption / re-key: may open with the previous key only
            continue
        if not d.encrypted:
            continue
        slots = (_state(d) or {}).get("slots") or []
        if not any(s.get("role") == "headset" and s.get("tag") == hid for s in slots):
            out.append(d)
    return out


def crypt_in_progress() -> list[Drive]:
    """Drives whose encryption / re-key is running, queued or unfinished. A request that
    has not started (ENCRYPT_REQUESTED) and a row whose SSD was erased or re-initialized
    (no fs_uuid) depend on no key, so they do not count."""
    from app.models import Job
    ids = {j.drive_id for j in Job.query.filter(Job.kind.in_(("encrypt", "rekey")),
                                                Job.status.in_(("queued", "running"))).all()}
    return [d for d in Drive.query.all()
            if d.id in ids or (d.fs_uuid and d.crypt_pending and d.crypt_pending != ENCRYPT_REQUESTED)]


def cancel_problem(app, drive) -> str | None:
    """Why the pending encryption / re-key of ``drive`` cannot be cancelled (None: it can).
    Only one that has not started: once cryptsetup has begun rewriting the SSD, it must be
    finished (the drive cannot be read until then)."""
    from app.models import Job
    from app.services import drive_manager
    if not drive.crypt_pending:
        return f"no encryption or new master key is pending for {drive.name}"
    if drive.id in drive_manager._crypt_busy or Job.query.filter(
            Job.drive_id == drive.id, Job.kind.in_(("keys", "encrypt", "rekey", "erase")),
            Job.status.in_(("queued", "running"))).count():
        return f"a key or encryption job for {drive.name} is queued or running; cancel that job instead"
    if drive.crypt_pending == ENCRYPT_REQUESTED:
        return None
    # Started (or maybe started): only the drive itself can tell.
    try:
        dev = drive_manager.device_of(app, drive)
        if dev is None:
            return (f"it may have started on {drive.name} before it left the dock; it can only be cancelled "
                    "with the drive in the dock")
        settled = _settled(app, dev)
    except DriveError as exc:
        return f"could not check {drive.name}: {exc}"
    if not settled:
        return (f"the {'encryption' if drive.crypt_pending == ENCRYPT else 'new master key'} of {drive.name} has "
                "started on the SSD (or its recovery passphrase is not back yet); it must be finished (Resume)")
    return None


def overview(app) -> dict:
    """Everything the Keys page shows (no secrets)."""
    st = keystore(app, fresh=True)
    drives = Drive.query.filter(Drive.fs_uuid.isnot(None)).order_by(Drive.name).all()
    rows = []
    for d in drives:
        s = summarize(d, st)
        rows.append({"id": d.id, "name": d.name, "present": bool(d.present), "encrypted": d.encrypted,
                     "state": s["state"], "text": s["text"], "slots": s["slots"],
                     "checked_at": d.key_checked_at.isoformat() + "Z" if d.key_checked_at else None,
                     "master_key_at": d.master_key_at.isoformat() + "Z" if d.master_key_at else None,
                     "header_backup_at": d.header_backup_at.isoformat() + "Z" if d.header_backup_at else None})
    counts = {}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    return {"keystore": st, "ready": bool(st.get("headset") and st.get("recovery")),
            "encrypt_new": bool(app.config.get("ENCRYPT_NEW_DRIVES", True)),
            "drives": rows, "counts": counts,
            "prev_outstanding": [d.name for d in outstanding_prev(app)] if st.get("prev") else []}
