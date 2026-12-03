"""
Keys API: headset's key, the recovery passphrase, and the key slots of each drive.

There is no login on 321Backup: anyone who can reach the web UI can use these routes.
Passphrases generated here are returned ONCE in the response body and kept in memory
only until they are confirmed (15 minutes at most). They are never logged, stored in
the database or put in an event. Over plain HTTP they cross the network unencrypted.
"""
import logging

from flask import Blueprint, current_app, jsonify, request

from app import db
from app.models import Drive
from app.routes._helpers import err
from app.services import drive_keys, jobs
from app.services.drives import get_backend
from app.services.drives.base import DriveError
from app.services.events import event

logger = logging.getLogger(__name__)

keys_api_bp = Blueprint("keys_api", __name__)

CRYPT_KINDS = ("keys", "encrypt", "rekey", "erase")


def _app():
    return current_app._get_current_object()


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _drive(drive_id: int):
    drive = db.session.get(Drive, drive_id)
    if drive is None:
        return None, err(f"drive #{drive_id} not found", 404)
    return drive, None


def _crypt_job_running(drive) -> bool:
    from app.models import Job
    from app.services import drive_manager
    if drive.id in drive_manager._crypt_busy:
        return True
    return Job.query.filter(Job.drive_id == drive.id, Job.kind.in_(CRYPT_KINDS),
                            Job.status.in_(("queued", "running"))).count() > 0


def _docked(drive):
    """(device, error response) for a synchronous key operation on ``drive``."""
    from app.services import drive_manager
    if not drive.present:
        return None, err(f"{drive.name} is not in the dock", 409)
    if _crypt_job_running(drive):
        return None, err(f"the keys or the encryption of {drive.name} are being changed; try again when that "
                         "job has finished", 409)
    try:
        dev = drive_manager.device_of(_app(), drive)
    except DriveError as exc:
        return None, err(str(exc), 409)
    if dev is None:
        return None, err(f"{drive.name} is not in the dock", 409)
    if not dev.encrypted:
        return None, err(f"{drive.name} is not encrypted", 409)
    return dev, None


def _job(job):
    return jsonify({"job": job.to_dict()}), 202


def _confirm_name(drive) -> bool:
    return _body().get("confirm") == drive.name


def _keystore_or_503(fresh: bool = True):
    """(key store status, error response): an error when the helper could not be asked,
    which must never be taken for "no keys set up"."""
    st = drive_keys.keystore(_app(), fresh=fresh)
    if st.get("unavailable"):
        return None, err(f"the key store could not be read ({st.get('problem')}); try again in a minute", 503)
    return st, None


# ── key store ────────────────────────────────────────────────────────────

@keys_api_bp.route("/keys", methods=["GET"])
def overview():
    return jsonify(drive_keys.overview(_app()))


@keys_api_bp.route("/keys/init", methods=["POST"])
def keystore_init():
    try:
        msg = get_backend(_app()).keystore_init()
    except DriveError as exc:
        return err(str(exc), 500)
    drive_keys.forget_cache()
    if msg == "headset key created":
        event("WARNING", "KEYS_HEADSET_CREATED", "headset's drive key was created")
    return jsonify({"ok": True, "message": msg})


@keys_api_bp.route("/keys/recovery/new", methods=["POST"])
def recovery_new():
    """Generate a recovery passphrase. It is stored only after /confirm."""
    st, e = _keystore_or_503()
    if e:
        return e
    if not st.get("headset"):
        return err("create headset's key first", 409)
    pw = drive_keys.new_passphrase()
    token = drive_keys.stage("recovery", pw)
    return jsonify({"token": token, "passphrase": pw, "id": drive_keys.recovery_id(pw),
                    "expires_s": drive_keys.PENDING_SECONDS, "replaces": (st.get("recovery") or {}).get("id")})


def _store_recovery(pw: str, how: str):
    app = _app()
    st, e = _keystore_or_503()
    if e:
        return e
    rid = drive_keys.recovery_id(pw)
    old = (st.get("recovery") or {}).get("id")
    try:
        get_backend(app).recovery_set(pw, rid)
    except DriveError as exc:
        return err(str(exc), 500)
    drive_keys.forget_cache()
    if old != rid:
        event("WARNING", "KEYS_RECOVERY_CHANGED",
              f"recovery passphrase {rid} {how}" + (f" (replaces {old}; drives get it in the dock or when they "
                                                    "come back)" if old else ""), recovery=rid)
    queued = drive_keys.queue_key_sync_all(app, trigger="keys")
    return jsonify({"ok": True, "id": rid, "queued": queued})


@keys_api_bp.route("/keys/recovery/confirm", methods=["POST"])
def recovery_confirm():
    b = _body()
    try:
        item = drive_keys.take(b.get("token"), "recovery", b.get("last_group"))
    except ValueError as exc:
        return err(str(exc), 400)
    resp = _store_recovery(item["pass"], "set")
    if isinstance(resp, tuple) and resp[1] >= 400:
        # Not stored (helper busy, a timeout): the person has it on paper; let them retry.
        drive_keys.put_back(b.get("token"), item)
    return resp


@keys_api_bp.route("/keys/recovery/adopt", methods=["POST"])
def recovery_adopt():
    """Use a recovery passphrase someone already has on paper (e.g. headset was rebuilt)."""
    pw = drive_keys.normalize(_body().get("passphrase"))
    if not drive_keys.valid_passphrase(pw):
        return err("that does not look like a 321Backup passphrase (6 groups of 4 letters and digits)", 400)
    return _store_recovery(pw, "entered by hand")


@keys_api_bp.route("/keys/recovery/cancel", methods=["POST"])
def recovery_cancel():
    drive_keys.discard(_body().get("token"))
    return jsonify({"ok": True})


@keys_api_bp.route("/keys/headset/rotate", methods=["POST"])
def headset_rotate():
    app = _app()
    busy = drive_keys.crypt_in_progress()
    if busy:
        return err("finish the encryption / new master key of " + ", ".join(d.name for d in busy)
                   + " first: it may only open with the current headset key until then", 409)
    try:
        msg = get_backend(app).keystore_rotate()
    except DriveError as exc:
        return err(str(exc), 409)
    drive_keys.forget_cache()
    st = drive_keys.keystore(app, fresh=True)
    event("WARNING", "KEYS_HEADSET_ROTATED",
          f"headset's drive key replaced by {(st.get('headset') or {}).get('id')}; the previous one is kept until "
          "every drive has the new one")
    queued = drive_keys.queue_key_sync_all(app, trigger="keys")
    return jsonify({"ok": True, "message": msg, "queued": queued})


@keys_api_bp.route("/keys/headset/forget-prev", methods=["POST"])
def headset_forget_prev():
    app = _app()
    left = drive_keys.outstanding_prev(app)
    busy = drive_keys.crypt_in_progress()
    if busy:
        return err("the encryption / new master key of " + ", ".join(d.name for d in busy) + " has not "
                   "finished; it may need the previous key to resume. Finish it first", 409)
    if left and (_body().get("confirm") or "") != "FORGET":
        names = ", ".join(d.name for d in left)
        return err(f"{names} may still need the previous key. Bring them to the dock first, or confirm with "
                   "FORGET (afterwards only the recovery passphrase or a personal key opens them)", 409)
    try:
        msg = get_backend(app).keystore_forget_prev()
    except DriveError as exc:
        return err(str(exc), 500)
    drive_keys.forget_cache()
    event("WARNING", "KEYS_PREV_FORGOTTEN", "the previous headset key was deleted"
          + (f" ({len(left)} drive(s) had not moved to the new one)" if left else ""))
    return jsonify({"ok": True, "message": msg})


@keys_api_bp.route("/keys/test", methods=["POST"])
def test_passphrase():
    """Which key slot of a docked drive a typed passphrase opens (nothing is changed)."""
    b = _body()
    pw = drive_keys.normalize(b.get("passphrase"))
    if not pw or len(pw) > 200:
        return err("type a passphrase", 400)
    try:
        drive_id = int(b.get("drive_id"))
    except (TypeError, ValueError, OverflowError):
        return err("choose a drive in the dock", 400)
    drive, e = _drive(drive_id)
    if e:
        return e
    dev, e = _docked(drive)
    if e:
        return e
    try:
        slot = get_backend(_app()).luks_test(dev, "stdin", passphrase=pw)
    except DriveError as exc:
        return err(str(exc), 500)
    if slot is None:
        return jsonify({"ok": False, "slot": None, "message": f"this passphrase does not open {drive.name}"})
    s = next((x for x in drive_keys.summarize(drive)["slots"] if x["slot"] == slot), {})
    role = s.get("role") or "unknown"
    what = {"recovery": "the recovery passphrase", "extra": f"personal key {s.get('label') or ''}".strip(),
            "headset": "a headset key"}.get(role, "a key 321Backup did not add")
    return jsonify({"ok": True, "slot": slot, "role": role, "status": s.get("status"),
                    "message": f"opens {drive.name} (slot {slot}: {what})"})


# ── per drive ────────────────────────────────────────────────────────────

@keys_api_bp.route("/drives/<int:drive_id>/keys", methods=["GET"])
def drive_keys_state(drive_id: int):
    drive, e = _drive(drive_id)
    if e:
        return e
    st = drive_keys.keystore(_app())
    return jsonify({"drive": drive.name, **drive_keys.summarize(drive, st), "present": bool(drive.present),
                    "ready": bool(st.get("headset") and st.get("recovery")),
                    "keystore_problem": st.get("problem") if st.get("unavailable") else None,
                    # A job is changing it now: "Resume now" would only queue a second one.
                    "busy": _crypt_job_running(drive),
                    "can_cancel": bool(drive.crypt_pending == drive_keys.ENCRYPT_REQUESTED
                                       or (drive.crypt_pending and drive.present)),
                    "encrypted": drive.encrypted, "crypt_pending": drive.crypt_pending,
                    "master_key_at": drive.master_key_at.isoformat() + "Z" if drive.master_key_at else None,
                    "header_backup_at": drive.header_backup_at.isoformat() + "Z" if drive.header_backup_at else None})


@keys_api_bp.route("/drives/<int:drive_id>/keys/sync", methods=["POST"])
def drive_key_sync(drive_id: int):
    drive, e = _drive(drive_id)
    if e:
        return e
    if not drive.present:
        return err(f"{drive.name} is not in the dock", 409)
    return _job(jobs.submit("keys", "drive_keys.run_key_sync", drive_id=drive.id,
                            params={"drive_id": drive.id}, trigger="manual", dedupe="queued"))


@keys_api_bp.route("/drives/<int:drive_id>/keys/add", methods=["POST"])
def drive_key_add(drive_id: int):
    """Generate a personal key for one drive; it is added after /confirm."""
    drive, e = _drive(drive_id)
    if e:
        return e
    dev, e = _docked(drive)
    if e:
        return e
    raw = _body().get("label")
    problem = drive_keys.label_problem(raw)
    if problem:
        return err(problem, 400)
    label = drive_keys._clean_label(raw)
    pw = drive_keys.new_passphrase()
    token = drive_keys.stage("extra", pw, drive_id=drive.id, label=label)
    return jsonify({"token": token, "passphrase": pw, "label": label, "expires_s": drive_keys.PENDING_SECONDS})


@keys_api_bp.route("/drives/<int:drive_id>/keys/add/confirm", methods=["POST"])
def drive_key_add_confirm(drive_id: int):
    drive, e = _drive(drive_id)
    if e:
        return e
    b = _body()
    staged = drive_keys.peek(b.get("token"), "extra")
    if staged is not None and staged.get("drive_id") != drive.id:
        return err("this key was generated for another drive", 400)
    dev, e = _docked(drive)          # before the staged passphrase is used up
    if e:
        return e
    try:
        item = drive_keys.take(b.get("token"), "extra", b.get("last_group"))
    except ValueError as exc:
        return err(str(exc), 400)
    tag = drive_keys._new_tag()
    try:
        slot = get_backend(_app()).luks_add(dev, "headset", "stdin", "extra", tag, item["label"],
                                            passphrase=item["pass"])
    except DriveError as exc:
        # Not added (helper busy, a timeout): keep it so the confirm can be retried.
        drive_keys.put_back(b.get("token"), item)
        return err(str(exc), 500)
    try:
        drive_keys.record_state(_app(), drive, dev)
    except DriveError as exc:
        logger.warning("key slots of %s could not be re-read after adding a key: %s", drive.name, exc)
    event("INFO", "DRIVE_KEY_ADDED", f"personal key '{item['label']}' added to {drive.name} (slot {slot})",
          drive=drive.name, slot=slot)
    return jsonify({"ok": True, "slot": slot, "label": item["label"]})


@keys_api_bp.route("/drives/<int:drive_id>/keys/remove", methods=["POST"])
def drive_key_remove(drive_id: int):
    drive, e = _drive(drive_id)
    if e:
        return e
    try:
        slot = int(_body().get("slot"))
    except (TypeError, ValueError, OverflowError):
        return err("which key slot?", 400)
    dev, e = _docked(drive)
    if e:
        return e
    try:
        dump = get_backend(_app()).luks_dump(dev)
    except DriveError as exc:
        return err(str(exc), 500)
    # Without the key store's ids every managed slot would look "old" and removable.
    st, e = _keystore_or_503()
    if e:
        return e
    fresh = drive_keys.describe(dump, st)
    s = next((x for x in fresh["slots"] if x["slot"] == slot), None)
    if s is None:
        return err(f"{drive.name} has no key slot {slot}", 400)
    if s["role"] in ("headset", "recovery") and s["status"] == "current":
        return err("headset's current key and the current recovery passphrase are managed by 321Backup and "
                   "cannot be removed here", 400)
    try:
        get_backend(_app()).luks_kill(dev, slot)
    except DriveError as exc:
        return err(str(exc), 400)
    what = f"personal key '{s['label']}'" if s and s["role"] == "extra" else f"key slot {slot}"
    event("WARNING", "DRIVE_KEY_REMOVED", f"{what} removed from {drive.name}", drive=drive.name, slot=slot)
    try:
        drive_keys.record_state(_app(), drive, dev, st=st)
    except Exception:                      # the slot is gone either way; the next check records it
        logger.exception("could not record the key slots of %s", drive.name)
    return jsonify({"ok": True})


@keys_api_bp.route("/drives/<int:drive_id>/encrypt", methods=["POST"])
def drive_encrypt(drive_id: int):
    drive, e = _drive(drive_id)
    if e:
        return e
    try:
        ready = drive_keys.ready(_app(), fresh=True)
    except DriveError as exc:
        return err(str(exc), 503)
    if not ready:
        return err("set a recovery passphrase on the Keys page first", 409)
    if drive.encrypted and not drive.crypt_pending:
        return err(f"{drive.name} is already encrypted", 409)
    if _crypt_job_running(drive):
        return err(f"the keys or the encryption of {drive.name} are already being changed", 409)
    if not drive.present:
        if not drive.crypt_pending:
            # Only a request: nothing is written until it is docked, so it can be cancelled.
            drive.crypt_pending = drive_keys.ENCRYPT_REQUESTED
            db.session.commit()
        return jsonify({"ok": True, "message": f"{drive.name} is encrypted when it is next in the dock"})
    return _job(jobs.submit("encrypt", "drive_keys.run_encrypt", drive_id=drive.id,
                            params={"drive_id": drive.id}, trigger="manual", dedupe="queued"))


@keys_api_bp.route("/drives/<int:drive_id>/rekey", methods=["POST"])
def drive_rekey(drive_id: int):
    drive, e = _drive(drive_id)
    if e:
        return e
    if not _confirm_name(drive):
        return err(f"type the drive name ({drive.name}) to confirm", 400)
    if not drive.encrypted:
        return err(f"{drive.name} is not encrypted", 409)
    if not drive.present:
        return err(f"{drive.name} is not in the dock", 409)
    if _crypt_job_running(drive):
        return err(f"the keys or the encryption of {drive.name} are already being changed", 409)
    return _job(jobs.submit("rekey", "drive_keys.run_rekey", drive_id=drive.id,
                            params={"drive_id": drive.id}, trigger="manual", dedupe="queued"))


@keys_api_bp.route("/drives/<int:drive_id>/encrypt/cancel", methods=["POST"])
def drive_crypt_cancel(drive_id: int):
    """Drop a pending encryption / new master key that has not started on the SSD."""
    drive, e = _drive(drive_id)
    if e:
        return e
    problem = drive_keys.cancel_problem(_app(), drive)
    if problem:
        return err(problem, 409)
    pending = drive.crypt_pending
    what = "encryption" if pending in (drive_keys.ENCRYPT, drive_keys.ENCRYPT_REQUESTED) else "new master key"
    # The checks above took a while (the drive was asked); clear only if nothing started
    # meanwhile (an insert or "Resume" may have queued the job and changed the state).
    if _crypt_job_running(drive):
        db.session.rollback()
        return err(f"a key or encryption job for {drive.name} started meanwhile; cancel that job instead", 409)
    n = Drive.query.filter(Drive.id == drive.id, Drive.crypt_pending == pending).update(
        {"crypt_pending": None, "crypt_error": None}, synchronize_session=False)
    db.session.commit()
    if not n:
        return err(f"the state of {drive.name} changed meanwhile; reload and try again", 409)
    event("INFO", "DRIVE_CRYPT_CANCELLED", f"the {what} of {drive.name} was cancelled before it started",
          drive=drive.name)
    return jsonify({"ok": True, "message": f"the {what} of {drive.name} is cancelled"})


@keys_api_bp.route("/drives/<int:drive_id>/erase", methods=["POST"])
def drive_erase(drive_id: int):
    drive, e = _drive(drive_id)
    if e:
        return e
    if not _confirm_name(drive):
        return err(f"type the drive name ({drive.name}) to confirm", 400)
    if not drive.encrypted:
        return err(f"{drive.name} is not encrypted; erase it by initializing it again", 409)
    if not drive.present:
        return err(f"{drive.name} is not in the dock", 409)
    return _job(jobs.submit("erase", "drive_keys.run_erase", drive_id=drive.id,
                            params={"drive_id": drive.id}, trigger="manual", dedupe="queued"))
