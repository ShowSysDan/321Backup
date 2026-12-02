"""A hand-made status snapshot for the SSH readout tests and screenshots: one drive of
every kind of bay state, alerts at both levels and a log with long lines."""
from __future__ import annotations


def drive_bay(pos, name, **kw):
    b = {"pos": pos, "bay": f"usb 2-1.{pos}", "kind": "drive", "dev_path": f"/dev/sd{chr(97 + pos)}",
         "model": "Samsung SSD 870 EVO 500GB", "serial": f"S7EWNS0L00000{pos}X", "size_bytes": 500107862016,
         "safe": True, "busy": False, "mounted": False, "identifying": False, "identify_left": None,
         "name": name, "claims": None, "state": "idle", "state_kind": "idle", "progress": None,
         "newest_night": "2026-12-01", "oldest_night": "2026-11-18", "night_count": 14,
         "free_bytes": 312 * 1024 ** 3, "used_bytes": 153 * 1024 ** 3,
         "reserve_bytes": 50010786201, "reserve_percent": 10, "capacity_bytes": 500107862016,
         "smart": {"verdict": "ok", "wear": 1, "temp": 30, "error": None}, "errors": [], "suggested": False}
    b.update(kw)
    return b


def other_bay(pos, kind, **kw):
    b = {"pos": pos, "bay": f"usb 2-1.{pos}", "kind": kind, "dev_path": f"/dev/sd{chr(97 + pos)}",
         "model": "Samsung SSD 870 EVO 500GB", "serial": f"S7EWNS0L00000{pos}X", "size_bytes": 500107862016,
         "safe": True, "busy": False, "mounted": False, "identifying": False, "identify_left": None,
         "name": None, "claims": None, "state": "idle", "state_kind": "idle", "progress": None,
         "newest_night": None, "night_count": None, "free_bytes": None, "capacity_bytes": None,
         "smart": None, "errors": [], "suggested": False}
    b.update(kw)
    return b


EVENTS = [
    ("12-02 14:03", "INFO", "NIGHT_COPIED", "copied 2026-12-01 to Blue-1 (2 databases, 3.1 GiB), verified"),
    ("12-02 14:01", "WARNING", "SMART_HOT", "Blue-2: temperature is 63 °C (warning above 60 °C). Check the dock's airflow"),
    ("12-02 13:58", "INFO", "DRIVE_INSERTED", "Blue-1 inserted"),
    ("12-02 13:40", "ERROR", "SYNC_FAILED", "Grey-3: copy of 2026-11-30 failed: No space left on device while writing ProductionDatabase.dump; old nights are kept until a copy succeeds again"),
    ("12-02 12:00", "INFO", "SMART_SELFTEST", "Blue-1: short self-test started (about 2 min; read-only, inside the SSD)"),
    ("12-02 06:15", "INFO", "SMART_OK", "Blue-2: SMART looks healthy again"),
    ("12-02 03:30", "INFO", "DAILY_SYNC", "queued a sync of 2 drive(s)"),
    ("12-02 02:41", "INFO", "SOURCE_NIGHT", "2026-12-02 refresh done, 2 databases, 3.2 GiB"),
    ("12-01 23:58", "INFO", "VERIFY_OK", "verify restore of 2026-12-01 from Blue-1 ok: 2 of 2 databases match"),
    ("12-01 18:20", "WARNING", "DRIVE_REMOVED_EARLY", "Grey-3 was removed while it was mounted"),
    ("12-01 18:19", "INFO", "TERMINAL_CONNECT", "status readout: 10.201.2.50 connected (xterm-256color 120x34)"),
]


def demo_snapshot() -> dict:
    return {
        "version": "0.3.0", "hostname": "headset", "clock": "14:03:07", "date": "2026-12-02",
        # Grey-3 "removed too early" is an alert that counts against health: DOWN, as Uptime Kuma sees it.
        "health": {"level": "down", "message": "Grey-3 removed too early"},
        "next_sync": "Thu 03:30", "next_verify": "Sun 23:00",
        "hold": {"on": False, "reason": ""},
        "bays": [
            drive_bay(1, "Blue-1", suggested=True),
            drive_bay(2, "Blue-2", safe=False, busy=True, mounted=True, state="copying 2026-12-02",
                      state_kind="job", progress=45, newest_night="2026-12-01", night_count=13,
                      free_bytes=198 * 1024 ** 3,
                      smart={"verdict": "warn", "wear": 3, "temp": 63, "error": None}),
            other_bay(3, "blank", model="Samsung SSD 870 EVO 500GB", identifying=True, identify_left=17),
            {"pos": 4, "bay": "usb 2-1.4", "kind": "empty"},
        ],
        "extra": [],
        "alerts": [
            {"level": "warning", "short": "Blue-2 SMART warning",
             "message": "Blue-2: temperature is 63 °C (warning above 60 °C). Check the dock's airflow. See \"Drive health\" in docs/OPERATIONS.md."},
            {"level": "danger", "short": "Grey-3 removed too early",
             "message": "Grey-3 was removed while it was not safe to remove (mounted) at 2026-12-01 18:20 UTC. Put it back in the dock."},
        ],
        "events": [{"time": t, "level": lv, "code": c, "message": m} for t, lv, c, m in EVENTS],
        "offsite": [{"name": "Grey-3", "newest_night": "2026-11-23", "days": 9},
                    {"name": "Grey-4", "newest_night": "2026-11-16", "days": 16}],
        "take": {"name": "Blue-1", "reason": "Take Blue-1: it holds the newest night (2026-12-01)."},
        "errors": {},
    }
