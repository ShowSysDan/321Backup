"""
SQLAlchemy models for 321Backup's own state (SQLite).

All timestamps are naive UTC (datetime.utcnow()); the UI converts to local time.
"""
import json
from datetime import datetime

from app import db


def _iso(dt):
    return dt.isoformat() + "Z" if dt else None


def _date(d):
    return d.isoformat() if d else None


def parse_repair_nights(raw) -> dict:
    """Drive.repair_nights → {night: intent}. Accepts the old list form (intent "write")."""
    try:
        v = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    if isinstance(v, list):
        return {str(x): "write" for x in v}
    if isinstance(v, dict):
        return {str(k): ("delete" if val == "delete" else "write") for k, val in v.items()}
    return {}


# ── Settings ──────────────────────────────────────────────────────────────

class AppSetting(db.Model):
    __tablename__ = "app_settings"

    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text, nullable=False, default="")
    value_type = db.Column(db.String(16), default="string")
    label = db.Column(db.String(100))
    description = db.Column(db.String(512))
    group_name = db.Column(db.String(64))
    sensitive = db.Column(db.Boolean, default=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ── Drives ────────────────────────────────────────────────────────────────

class Drive(db.Model):
    """A 321Backup-initialized SSD. Rows persist while the drive is offsite."""
    __tablename__ = "drives"

    id = db.Column(db.Integer, primary_key=True)
    uuid = db.Column(db.String(36), unique=True, nullable=False)
    name = db.Column(db.String(64), unique=True, nullable=False)
    fs_uuid = db.Column(db.String(64), index=True)
    serial = db.Column(db.String(128))
    model = db.Column(db.String(128))
    capacity_bytes = db.Column(db.BigInteger)
    first_seen = db.Column(db.DateTime, default=datetime.utcnow)
    last_seen = db.Column(db.DateTime)
    present = db.Column(db.Boolean, default=False, nullable=False)
    device_path = db.Column(db.String(64))
    bay = db.Column(db.String(32))
    last_sync_at = db.Column(db.DateTime)
    last_sync_status = db.Column(db.String(16))
    last_scrub_at = db.Column(db.DateTime)
    used_bytes = db.Column(db.BigInteger)
    free_bytes = db.Column(db.BigInteger)
    notes = db.Column(db.Text)
    # Set (to the reason) when a copy to this drive failed: scheduled/insert syncs then
    # stop pruning old nights until a night is copied and verified again (sync.py).
    prune_hold = db.Column(db.Text)
    # Set when the drive is mounted read-write and cleared by a clean unmount. Still set
    # when the drive comes back means it was pulled (or the app died) while mounted: the
    # next mount runs e2fsck -p first (drive_manager._mount_new).
    dirty_since = db.Column(db.DateTime)
    # Set when the drive left the dock while it was not safe to remove (mounted, or a
    # job was using or waiting for it). Cleared by the repair that runs on reinsert.
    unsafe_removal_at = db.Column(db.DateTime)
    unsafe_removal_detail = db.Column(db.Text)
    # JSON {"YYYY-MM-DD": "write"|"delete"} of the nights a job was writing or deleting
    # when it stopped unexpectedly (older versions stored a plain list = "write"). The
    # repair on reinsert re-checks the written ones and finishes deleting the others.
    repair_nights = db.Column(db.Text)
    # Last e2fsck result that needs a person: set when e2fsck could not fix everything.
    fsck_problem = db.Column(db.Text)
    last_fsck_at = db.Column(db.DateTime)
    # When the drive last went from absent to present (set by the dock poll). "Which drive
    # do I take?" prefers the up-to-date drive that has been in the dock the longest, so
    # drives rotate and the one that just came back stays to receive tonight's copy.
    inserted_at = db.Column(db.DateTime)
    # SMART summary of the newest reading (app/services/health.py; history in drive_health).
    smart_checked_at = db.Column(db.DateTime)
    smart_verdict = db.Column(db.String(8))          # ok | warn | fail | unknown
    smart_passed = db.Column(db.Boolean)             # smartctl's overall verdict (None = not reported)
    smart_wear_pct = db.Column(db.Integer)
    smart_temp_c = db.Column(db.Integer)
    smart_summary = db.Column(db.Text)
    smart_error = db.Column(db.Text)                 # why the last reading failed (cleared by a good one)
    smart_error_at = db.Column(db.DateTime)
    smart_selftest_at = db.Column(db.DateTime)       # last short self-test started from 321Backup
    # Presence history (app/services/usage.py; one DriveVisit row per stay in the dock).
    removed_at = db.Column(db.DateTime)              # when it last left the dock (None while in it)
    away_alerted_at = db.Column(db.DateTime)         # DRIVE_AWAY_LONG sent for the current absence
    # Automatic retry of a partial/failed sync (sync._after_sync, usage.retry_due).
    sync_retry_count = db.Column(db.Integer, default=0)  # retries used in the current streak
    sync_retry_at = db.Column(db.DateTime)           # next automatic retry (None = none planned)
    sync_retry_reason = db.Column(db.Text)           # why the last sync did not finish
    # Encryption (app/services/drive_keys.py). No secret is ever stored here.
    encrypted = db.Column(db.Boolean)                # LUKS2 container (None = not seen yet)
    key_state = db.Column(db.Text)                   # JSON: key slots found at the last key check
    key_checked_at = db.Column(db.DateTime)
    crypt_pending = db.Column(db.String(16))         # "encrypt" | "rekey": run (or resume) on insert; "encrypt_req": requested, not started (cancellable)
    crypt_error = db.Column(db.Text)                 # last key / encryption failure (cleared by success)
    master_key_at = db.Column(db.DateTime)           # when its data key (master key) was last made
    header_backup_at = db.Column(db.DateTime)

    nights = db.relationship(
        "DriveNight", back_populates="drive", cascade="all, delete-orphan",
        order_by="DriveNight.night.desc()",
    )

    @property
    def repair_night_intents(self) -> dict:
        """{night: "write"|"delete"} (a legacy list means "write" for every night)."""
        return parse_repair_nights(self.repair_nights)

    @property
    def repair_night_list(self) -> list:
        return sorted(self.repair_night_intents)

    def smart_dict(self) -> dict:
        try:
            from flask import current_app
            if not current_app.config.get("SMART_ENABLED", True):
                # Monitoring is off: no (stale) verdict on badges and in the readout.
                return {"verdict": None, "checked_at": _iso(self.smart_checked_at), "passed": None,
                        "wear_pct_used": self.smart_wear_pct, "temp_c": None,
                        "summary": "SMART monitoring is off (SMART_ENABLED)", "error": None, "error_at": None,
                        "selftest_at": _iso(self.smart_selftest_at), "off": True}
        except RuntimeError:
            pass
        return {"verdict": self.smart_verdict or None, "checked_at": _iso(self.smart_checked_at),
                "passed": self.smart_passed, "wear_pct_used": self.smart_wear_pct,
                "temp_c": self.smart_temp_c, "summary": self.smart_summary or None,
                "error": self.smart_error or None, "error_at": _iso(self.smart_error_at),
                "selftest_at": _iso(self.smart_selftest_at)}

    def to_dict(self, include_nights: bool = False) -> dict:
        d = {
            "id": self.id,
            "uuid": self.uuid,
            "name": self.name,
            "fs_uuid": self.fs_uuid,
            "serial": self.serial,
            "model": self.model,
            "capacity_bytes": self.capacity_bytes,
            "first_seen": _iso(self.first_seen),
            "last_seen": _iso(self.last_seen),
            "present": bool(self.present),
            "device_path": self.device_path,
            "bay": self.bay,
            "last_sync_at": _iso(self.last_sync_at),
            "last_sync_status": self.last_sync_status,
            "last_scrub_at": _iso(self.last_scrub_at),
            "used_bytes": self.used_bytes,
            "free_bytes": self.free_bytes,
            "notes": self.notes or "",
            "prune_hold": self.prune_hold or None,
            "dirty_since": _iso(self.dirty_since),
            "unsafe_removal_at": _iso(self.unsafe_removal_at),
            "unsafe_removal_detail": self.unsafe_removal_detail or "",
            "repair_nights": self.repair_night_list,
            "fsck_problem": self.fsck_problem or None,
            "last_fsck_at": _iso(self.last_fsck_at),
            "inserted_at": _iso(self.inserted_at),
            "smart": self.smart_dict(),
            "removed_at": _iso(self.removed_at),
            "sync_retry": {"count": self.sync_retry_count or 0, "at": _iso(self.sync_retry_at),
                           "reason": self.sync_retry_reason or None},
            "encrypted": self.encrypted,
            "crypt_pending": self.crypt_pending or None,
            "crypt_error": self.crypt_error or None,
            "key_checked_at": _iso(self.key_checked_at),
            "night_count": len([n for n in self.nights if n.status == "ok"]),
            "newest_night": _date(max((n.night for n in self.nights if n.status == "ok"), default=None)),
            "oldest_night": _date(min((n.night for n in self.nights if n.status == "ok"), default=None)),
        }
        if include_nights:
            d["nights"] = [n.to_dict() for n in self.nights]
        return d


class DriveVisit(db.Model):
    """One stay of a drive in the dock: from insert to removal (removed_at None = still in).
    ``away_before_s`` is how long it was out of the dock before this insert (None for its
    first visit or when the previous removal is not known)."""
    __tablename__ = "drive_visits"
    __table_args__ = (db.Index("ix_drive_visits_drive_in", "drive_id", "inserted_at"),)

    id = db.Column(db.Integer, primary_key=True)
    drive_id = db.Column(db.Integer, db.ForeignKey("drives.id", ondelete="CASCADE"), nullable=False)
    inserted_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    removed_at = db.Column(db.DateTime)
    bay = db.Column(db.String(32))
    away_before_s = db.Column(db.Integer)
    removal = db.Column(db.String(16))               # safe | unsafe (None while in the dock)
    removal_detail = db.Column(db.Text)

    drive = db.relationship("Drive", backref=db.backref("visits", cascade="all, delete-orphan",
                                                        passive_deletes=True, lazy="dynamic"))

    def to_dict(self) -> dict:
        end = self.removed_at or datetime.utcnow()
        return {
            "id": self.id,
            "drive_id": self.drive_id,
            "inserted_at": _iso(self.inserted_at),
            "removed_at": _iso(self.removed_at),
            "in_dock_s": max(0, int((end - self.inserted_at).total_seconds())) if self.inserted_at else None,
            "bay": self.bay,
            "away_before_s": self.away_before_s,
            "removal": self.removal,
            "removal_detail": self.removal_detail or "",
        }


class DriveNight(db.Model):
    """One night's backup folder on one drive."""
    __tablename__ = "drive_nights"
    __table_args__ = (db.UniqueConstraint("drive_id", "night", name="uq_drive_night"),)

    id = db.Column(db.Integer, primary_key=True)
    drive_id = db.Column(db.Integer, db.ForeignKey("drives.id", ondelete="CASCADE"), nullable=False, index=True)
    night = db.Column(db.Date, nullable=False)
    size_bytes = db.Column(db.BigInteger)
    file_count = db.Column(db.Integer)
    copied_at = db.Column(db.DateTime)
    verified_at = db.Column(db.DateTime)
    status = db.Column(db.String(16), default="ok")  # ok | corrupt | missing | partial
    manifest_sha256 = db.Column(db.String(64))
    detail = db.Column(db.Text)
    # Where this copy came from: "copied" = written and verified by this installation
    # (sync._finalize); "adopted" = found on the drive (sync._adopt_night). Set only by
    # those two and never cleared by a scrub: restores decide trust from it. NULL =
    # a row from a version before 0.2.1 (treated like "adopted").
    origin = db.Column(db.String(16))

    drive = db.relationship("Drive", back_populates="nights")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "drive_id": self.drive_id,
            "night": _date(self.night),
            "size_bytes": self.size_bytes,
            "file_count": self.file_count,
            "copied_at": _iso(self.copied_at),
            "verified_at": _iso(self.verified_at),
            "status": self.status,
            "detail": self.detail or "",
            "origin": self.origin or "unknown",
        }


class DriveHealth(db.Model):
    """One SMART reading of one drive (app/services/health.py). Key numbers as columns;
    the trimmed smartctl report zlib-compressed in ``raw`` (dropped after 30 days)."""
    __tablename__ = "drive_health"
    __table_args__ = (db.Index("ix_drive_health_drive_taken", "drive_id", "taken_at"),)

    id = db.Column(db.Integer, primary_key=True)
    drive_id = db.Column(db.Integer, db.ForeignKey("drives.id", ondelete="CASCADE"), nullable=False)
    serial = db.Column(db.String(128))               # the SSD that answered (normalized); see health._readings
    taken_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    trigger = db.Column(db.String(16))               # insert | after_sync | daily | manual
    verdict = db.Column(db.String(8))                # ok | warn | fail | unknown
    passed = db.Column(db.Boolean)
    power_on_hours = db.Column(db.Integer)
    power_cycles = db.Column(db.Integer)
    wear_pct_used = db.Column(db.Integer)
    tbw_bytes = db.Column(db.BigInteger)             # total bytes written by the host
    temp_c = db.Column(db.Integer)
    temp_max_c = db.Column(db.Integer)
    reallocated = db.Column(db.BigInteger)
    pending = db.Column(db.BigInteger)
    uncorrectable = db.Column(db.BigInteger)
    crc_errors = db.Column(db.BigInteger)
    unsafe_shutdowns = db.Column(db.BigInteger)
    program_fail = db.Column(db.BigInteger)
    erase_fail = db.Column(db.BigInteger)
    runtime_bad_block = db.Column(db.BigInteger)
    used_reserved = db.Column(db.BigInteger)
    problems = db.Column(db.Text)                    # JSON list from health.analyze()
    raw = db.Column(db.LargeBinary)

    drive = db.relationship("Drive", backref=db.backref("health_readings", cascade="all, delete-orphan",
                                                        passive_deletes=True, lazy="dynamic"))


# ── Source nights on headset ──────────────────────────────────────────────

class SourceNight(db.Model):
    """A /home/pgbackups/YYYY-MM-DD folder written by the 02:00 refresh."""
    __tablename__ = "source_nights"

    id = db.Column(db.Integer, primary_key=True)
    night = db.Column(db.Date, unique=True, nullable=False)
    path = db.Column(db.String(512), nullable=False)
    size_bytes = db.Column(db.BigInteger)
    file_count = db.Column(db.Integer)
    databases = db.Column(db.Text)        # JSON list of db names (from *.dump)
    log_status = db.Column(db.String(16), default="unknown")  # done | failed | running | unknown
    valid = db.Column(db.Boolean, default=False, nullable=False)
    checked_at = db.Column(db.DateTime)
    sums_origin = db.Column(db.String(16))  # script | app
    dir_mtime = db.Column(db.Float)
    present = db.Column(db.Boolean, default=True, nullable=False)  # still on headset?
    detail = db.Column(db.Text)            # JSON: {"problems": [...], "sums": {...}, "toc": {...}}

    @property
    def database_list(self) -> list:
        try:
            return json.loads(self.databases or "[]")
        except (ValueError, TypeError):
            return []

    @property
    def detail_dict(self) -> dict:
        try:
            v = json.loads(self.detail or "{}")
            return v if isinstance(v, dict) else {}
        except (ValueError, TypeError):
            return {}

    def to_dict(self) -> dict:
        det = self.detail_dict
        return {
            "id": self.id,
            "night": _date(self.night),
            "path": self.path,
            "size_bytes": self.size_bytes,
            "file_count": self.file_count,
            "databases": self.database_list,
            "log_status": self.log_status,
            "valid": bool(self.valid),
            "present": bool(self.present),
            "checked_at": _iso(self.checked_at),
            "sums_origin": self.sums_origin,
            "problems": det.get("problems", []),
        }


# ── Jobs ──────────────────────────────────────────────────────────────────

class Job(db.Model):
    __tablename__ = "jobs"
    # Per-drive lookups (status readout, health, usage, Kuma) run on every refresh.
    __table_args__ = (db.Index("ix_jobs_drive_id", "drive_id", "id"),)

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(32), nullable=False, index=True)
    handler = db.Column(db.String(64), nullable=False)
    drive_id = db.Column(db.Integer, db.ForeignKey("drives.id", ondelete="SET NULL"), nullable=True)
    night = db.Column(db.Date, nullable=True)
    params = db.Column(db.Text)  # JSON
    trigger = db.Column(db.String(16), default="manual")  # schedule | insert | manual
    status = db.Column(db.String(16), default="queued", index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)
    summary = db.Column(db.String(512))
    progress = db.Column(db.Integer, default=0)
    cancel_requested = db.Column(db.Boolean, default=False, nullable=False)

    drive = db.relationship("Drive")

    @property
    def params_dict(self) -> dict:
        try:
            v = json.loads(self.params or "{}")
            return v if isinstance(v, dict) else {}
        except (ValueError, TypeError):
            return {}

    def to_dict(self) -> dict:
        dur = None
        if self.started_at:
            dur = ((self.finished_at or datetime.utcnow()) - self.started_at).total_seconds()
        return {
            "id": self.id,
            "kind": self.kind,
            "drive_id": self.drive_id,
            "drive_name": self.drive.name if self.drive else None,
            "night": _date(self.night),
            "params": self.params_dict,
            "trigger": self.trigger,
            "status": self.status,
            "created_at": _iso(self.created_at),
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at),
            "duration_s": dur,
            "summary": self.summary or "",
            "progress": self.progress or 0,
            "cancel_requested": bool(self.cancel_requested),
        }


class JobLog(db.Model):
    __tablename__ = "job_logs"

    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.Integer, db.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    ts = db.Column(db.DateTime, default=datetime.utcnow)
    level = db.Column(db.String(8), default="INFO")
    message = db.Column(db.Text)

    def to_dict(self) -> dict:
        return {"id": self.id, "ts": _iso(self.ts), "level": self.level, "message": self.message}


# ── Verification results ──────────────────────────────────────────────────

class VerifyResult(db.Model):
    __tablename__ = "verify_results"

    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(db.Integer, db.ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    night = db.Column(db.Date)
    drive_id = db.Column(db.Integer, db.ForeignKey("drives.id", ondelete="SET NULL"), nullable=True)
    database = db.Column(db.String(128))
    ok = db.Column(db.Boolean, default=False)
    restored_name = db.Column(db.String(128))
    reference_name = db.Column(db.String(128))
    tables_expected = db.Column(db.Integer)
    tables_restored = db.Column(db.Integer)
    tables_reference = db.Column(db.Integer)
    rows_restored = db.Column(db.BigInteger)
    rows_reference = db.Column(db.BigInteger)
    size_restored = db.Column(db.BigInteger)
    size_reference = db.Column(db.BigInteger)
    mismatches = db.Column(db.Text)  # JSON list
    detail = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    drive = db.relationship("Drive")

    def to_dict(self) -> dict:
        try:
            mm = json.loads(self.mismatches or "[]")
        except (ValueError, TypeError):
            mm = []
        return {
            "id": self.id,
            "job_id": self.job_id,
            "night": _date(self.night),
            "drive_id": self.drive_id,
            "drive_name": self.drive.name if self.drive else None,
            "database": self.database,
            "ok": bool(self.ok),
            "restored_name": self.restored_name,
            "reference_name": self.reference_name,
            "tables_expected": self.tables_expected,
            "tables_restored": self.tables_restored,
            "tables_reference": self.tables_reference,
            "rows_restored": self.rows_restored,
            "rows_reference": self.rows_reference,
            "size_restored": self.size_restored,
            "size_reference": self.size_reference,
            "mismatches": mm,
            "detail": self.detail or "",
            "created_at": _iso(self.created_at),
        }


# ── Event feed (mirror of what goes to syslog) ────────────────────────────

class Event(db.Model):
    __tablename__ = "events"

    id = db.Column(db.Integer, primary_key=True)
    ts = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    level = db.Column(db.String(8), default="INFO")
    code = db.Column(db.String(48))
    message = db.Column(db.Text)

    def to_dict(self) -> dict:
        return {"id": self.id, "ts": _iso(self.ts), "level": self.level,
                "code": self.code, "message": self.message}


# ── Small persistent state (install id, last daily sync, ...) ─────────────

class AppState(db.Model):
    __tablename__ = "app_state"

    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


def get_state(key: str, default=None):
    row = db.session.get(AppState, key)
    return row.value if row is not None else default


def set_state(key: str, value) -> None:
    """Write one state value and commit."""
    row = db.session.get(AppState, key)
    if row is None:
        row = AppState(key=key)
        db.session.add(row)
    row.value = None if value is None else str(value)
    db.session.commit()
