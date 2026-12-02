"""Drive health (SMART): parsing smartctl JSON, analysis and alerts, the life forecast,
retention, scheduling, the API, the sim backend, and the helper's smart verbs (run with
a fake smartctl: no real disk is touched).

The fixtures in app/services/drives/smart_fixtures/ are built from the real report of a
Samsung 870 EVO 500GB on headset (smartctl -a -d sat, serial replaced), plus degrading,
failed, other-vendor, NVMe and "no SMART at all" variants."""
from __future__ import annotations

import copy
import json
import os
import pathlib
import subprocess
import time
from datetime import datetime, timedelta

import pytest

from conftest import apply_settings, run_job

from app import db
from app.models import Drive, DriveHealth, Event, Job
from app.services import alerts, drive_manager, health, jobs, take
from app.services.drives.base import DeviceInfo, DriveError
from app.services.drives.linux import LinuxBackend
from app.services.drives.sim import SMART_FIXTURES, SimBackend

from test_identify import ihelper  # noqa: F401  (fixture: the helper with fake tools)

J = {"Content-Type": "application/json"}
LBAS_WRITTEN = 33219742


def fixture(name: str) -> dict:
    with open(os.path.join(SMART_FIXTURES, name + ".json")) as fh:
        return json.load(fh)


def attr(report: dict, attr_id: int) -> dict:
    return next(a for a in report["ata_smart_attributes"]["table"] if a["id"] == attr_id)


# ── Parsing ──────────────────────────────────────────────────────────────

def test_parse_healthy_870_evo_matches_the_real_drive():
    s = health.parse(fixture("samsung_870evo_healthy"))
    assert s["model"] == "Samsung SSD 870 EVO 500GB" and s["firmware"] == "SVT04B6Q"
    assert s["serial"] == "S7EWNS0L000001X" and s["capacity_bytes"] == 500107862016
    assert s["passed"] is True and s["protocol"] == "ata" and s["smart_available"]
    assert (s["power_on_hours"], s["power_cycles"]) == (1, 18)
    assert s["wear_pct_used"] == 0 and s["wear_source"] == "device statistics"
    assert s["bytes_written"] == LBAS_WRITTEN * 512          # 17.0 GB
    assert (s["temp_c"], s["temp_max_c"]) == (30, 41)
    assert (s["reallocated"], s["uncorrectable"], s["crc_errors"]) == (0, 0, 0)
    assert (s["program_fail"], s["erase_fail"], s["runtime_bad_block"], s["used_reserved"]) == (0, 0, 0, 0)
    assert s["unsafe_shutdowns"] == 2 and "235" in s["unsafe_source"]
    assert s["pending"] is None                                # the 870 EVO has no attribute 197
    assert s["selftest"]["short_minutes"] == 2 and s["selftest"]["extended_minutes"] == 85
    assert s["selftest"]["last"] is None and s["error_log_count"] == 0
    problems = health.analyze(s)
    assert problems == [] and health.verdict(problems) == "ok"


def test_parse_falls_back_to_attributes_without_device_statistics():
    s = health.parse(fixture("samsung_870evo_no_devstats"))
    assert s["wear_pct_used"] == 0 and "177" in s["wear_source"]
    assert s["bytes_written"] == LBAS_WRITTEN * 512 and "241" in s["written_source"]
    assert s["temp_max_c"] == 41, "Samsung 190: VALUE = 100 - temperature, WORST = 100 - highest"
    r = fixture("samsung_870evo_no_devstats")
    attr(r, 177)["value"] = attr(r, 177)["worst"] = 88
    assert health.parse(r)["wear_pct_used"] == 12


def test_parse_degrading_and_failed():
    deg = health.parse(fixture("samsung_870evo_degrading"))
    assert deg["wear_pct_used"] == 17 and deg["temp_c"] == 63 and deg["reallocated"] == 12
    codes = [p["code"] for p in health.analyze(deg)]
    assert "SMART_HOT" in codes and "SMART_REALLOCATED" in codes
    assert health.verdict(health.analyze(deg)) == "warn"

    failed = health.parse(fixture("samsung_870evo_failed"))
    assert failed["passed"] is False and failed["failing_now"] == [{"id": 5, "name": "Reallocated_Sector_Ct"}]
    assert failed["selftest"]["last"]["passed"] is False and failed["error_log_count"] == 5
    problems = health.analyze(failed)
    codes = [p["code"] for p in problems]
    assert codes[0] == "SMART_FAILED" and problems[0]["level"] == "error"
    assert {"SMART_ATTR_FAILING", "SMART_SELFTEST_FAILED", "SMART_WORN_OUT"} <= set(codes)
    assert health.verdict(problems) == "fail"
    assert "Replace this drive" in health.summary_text(problems, "fail")


def test_parse_other_vendors():
    mx = health.parse(fixture("crucial_mx500"))
    assert mx["wear_pct_used"] == 7 and "202" in mx["wear_source"]
    assert mx["bytes_written"] == 23439532031 * 512 and "246" in mx["written_source"]
    assert (mx["temp_c"], mx["temp_max_c"]) == (35, 54)           # 194 raw '35 (Min/Max 16/54)'
    assert mx["unsafe_shutdowns"] == 37 and "174" in mx["unsafe_source"]
    assert mx["pending"] == 1 and mx["program_fail"] == 0
    # One pending sector, seen once: the MX500 quirk → a warning; still there next time → error.
    assert health.verdict(health.analyze(mx)) == "warn"
    assert [p["code"] for p in health.analyze(mx)][0] == "SMART_PENDING_ONE"
    assert health.verdict(health.analyze(mx, prev={"pending": 1})) == "fail"
    assert health.verdict(health.analyze(dict(mx, pending=2))) == "fail"

    ka = health.parse(fixture("kingston_a400"))
    assert ka["wear_pct_used"] == 4 and "231" in ka["wear_source"]
    assert ka["bytes_written"] == 5120 * 1024 ** 3                 # 241 Lifetime_Writes_GiB
    assert (ka["power_on_hours"], ka["power_cycles"]) == (2400, 150)
    assert ka["temp_c"] == 33 and ka["unsafe_shutdowns"] == 11 and "192" in ka["unsafe_source"]
    assert ka["reallocated"] is None and ka["crc_errors"] == 0              # 199 SATA_CRC_Error_Count
    assert health.verdict(health.analyze(ka)) == "ok"


def test_parse_nvme_and_missing_data_never_fail():
    nv = health.parse(fixture("nvme"))
    assert nv["protocol"] == "nvme" and nv["passed"] is True
    assert (nv["wear_pct_used"], nv["temp_c"], nv["power_on_hours"], nv["unsafe_shutdowns"]) == (3, 41, 4321, 21)
    assert nv["bytes_written"] == 23456789 * 512000 and nv["uncorrectable"] == 0
    assert health.verdict(health.analyze(nv)) == "ok"
    bad = fixture("nvme")
    bad["nvme_smart_health_information_log"].update(available_spare=5, media_errors=3)
    codes = [p["code"] for p in health.analyze(health.parse(bad))]
    assert "SMART_SPARE_LOW" in codes and "SMART_UNCORRECTABLE" in codes

    for report in (fixture("missing_fields"), {}, {"ata_smart_attributes": {"table": "junk"}},
                   {"ata_smart_attributes": {"table": [{"id": "x"}, {"id": 9, "raw": {"value": "?"}}, None]},
                    "smart_status": {"passed": "yes"}, "power_on_time": {"hours": True},
                    "ata_device_statistics": {"pages": [{"number": 7, "table": [None, {"name": 3}]}]}},
                   "not a dict"):
        s = health.parse(report)
        for k in ("passed", "power_on_hours", "wear_pct_used", "bytes_written", "temp_c", "reallocated"):
            assert s[k] is None, (k, report)
        assert health.verdict(health.analyze(s), s["smart_available"]) == "unknown"


def test_pack_keeps_the_report_small():
    r = fixture("samsung_870evo_failed")
    blob = health.pack(r)
    assert len(blob) < 4096 < len(json.dumps(r))
    back = health.unpack(blob)
    assert health.parse(back)["reallocated"] == 2210 and health.parse(back)["passed"] is False
    assert health.unpack(b"garbage") == {} and health.unpack(None) == {}


# ── Analysis: rises, thresholds ──────────────────────────────────────────

def _healthy() -> dict:
    return health.parse(fixture("samsung_870evo_healthy"))


def test_rises_since_the_reference_reading():
    ref, cur = _healthy(), _healthy()
    cur.update(reallocated=3, runtime_bad_block=3, used_reserved=3, crc_errors=2, unsafe_shutdowns=4)
    problems = {p["code"]: p for p in health.analyze(cur, ref)}
    media = problems["SMART_MEDIA_RISING"]
    assert media["level"] == "warning" and media["delta"]
    assert "reallocated sectors +3" in media["message"] and "bad blocks found +3" in media["message"]
    assert "SMART_REALLOCATED" not in problems, "the rise replaces the plain count"
    crc = problems["SMART_CRC_RISING"]
    assert crc["level"] == "warning" and "dock bay" in crc["message"] and "not the SSD" in crc["message"]
    power = problems["SMART_POWER_LOSS"]
    assert power["level"] == "info" and "pulled while powered?" in power["message"]
    assert health.verdict(list(problems.values())) == "warn"

    tied = {p["code"]: p for p in health.analyze(cur, ref, early_removal="it was mounted, 2026-12-01 10:00 UTC")}
    assert tied["SMART_POWER_LOSS"]["level"] == "warning" and "early removal" in tied["SMART_POWER_LOSS"]["message"]

    cur2 = _healthy()
    cur2.update(uncorrectable=2)
    p = {p["code"]: p for p in health.analyze(cur2, ref)}
    assert p["SMART_UNCORRECTABLE_RISING"]["level"] == "error"
    assert "SMART_UNCORRECTABLE" not in p, "the rise replaces the plain count"
    assert {q["code"] for q in health.analyze(cur2, None)} == {"SMART_UNCORRECTABLE"}

    cur3 = _healthy()
    cur3.update(pending=1)
    assert health.verdict(health.analyze(cur3, ref)) == "warn"            # once: maybe the firmware quirk
    assert health.verdict(health.analyze(cur3, ref, prev={"pending": 1})) == "fail"   # it stays: real
    cur3.update(pending=3)
    assert health.verdict(health.analyze(cur3, ref)) == "fail"
    assert health.analyze(_healthy(), _healthy()) == [], "no change, no problem"


def test_temperature_and_wear_thresholds():
    s = _healthy()
    s.update(temp_c=61)
    assert [p["code"] for p in health.analyze(s)] == ["SMART_HOT"]
    assert health.analyze(s, temp_warn_c=65) == []
    s = _healthy()
    s.update(wear_pct_used=80)
    assert [(p["code"], p["level"]) for p in health.analyze(s)] == [("SMART_WEAR", "warning")]
    s.update(wear_pct_used=95)
    assert [(p["code"], p["level"]) for p in health.analyze(s)] == [("SMART_WORN_OUT", "error")]
    s.update(wear_pct_used=85)
    assert health.analyze(s, wear_warn_pct=90) == []


# ── Forecast ─────────────────────────────────────────────────────────────

def _hist(days: list[float], wear: list, written: list) -> list[dict]:
    t0 = datetime(2026, 1, 1)
    return [{"taken_at": t0 + timedelta(days=d), "wear_pct_used": w, "bytes_written": b}
            for d, w, b in zip(days, wear, written)]


def test_forecast_needs_history():
    assert not health.forecast([], 300 * health.TB)["enough_history"]
    fc = health.forecast(_hist([0, 3], [0, 0], [0, 10 ** 9]), 300 * health.TB, now=datetime(2026, 1, 4))
    assert not fc["enough_history"] and fc["text"].startswith("Not enough history yet")
    assert fc["years_left"] is None


def test_forecast_linear_fit():
    now = datetime(2027, 1, 1)
    # wear 0 % → 10 % in a year: 90 % left at 10 %/year = 9 years.
    # writes 100 GB/day: 300 TB rated - 36.5 TB written = 263.5 TB at 0.1 TB/day = 2635 days = 7.2 years.
    days = [0, 91.25, 182.5, 273.75, 365]
    fc = health.forecast(_hist(days, [0, 2.5, 5, 7.5, 10], [d * 100e9 for d in days]), 300 * health.TB, now=now)
    assert fc["enough_history"] and fc["span_days"] == 365
    assert fc["wear"]["per_year_pct"] == pytest.approx(10, abs=0.01)
    assert fc["wear"]["years_left"] == pytest.approx(9.0, abs=0.05)
    assert fc["tbw"]["per_day_bytes"] == pytest.approx(100e9, rel=1e-6)
    assert fc["tbw"]["years_left"] == pytest.approx(2635 / 365, abs=0.05)
    assert fc["years_left"] == fc["tbw"]["years_left"]
    assert fc["text"].startswith("About 7 years left") and "300.0 TB rated" in fc["text"]
    assert fc["tbw"]["date"] == (now + timedelta(days=2635)).date().isoformat()


def test_forecast_flat_wear_and_unknown_rating():
    days = [0, 10, 20]
    fc = health.forecast(_hist(days, [0, 0, 0], [0, 5e9, 10e9]), None, now=datetime(2026, 1, 21))
    assert fc["enough_history"] and fc["years_left"] is None
    assert "wear has not measurably changed yet" in fc["text"] and "SMART_RATED_TBW" in fc["text"]
    fc = health.forecast(_hist(days, [0, 0, 0], [0, 1e9, 2e9]), 300 * health.TB, now=datetime(2026, 1, 21))
    assert fc["text"].startswith("More than 50 years left")
    assert health.years_text(0.5) == "about 6 months" and health.years_text(1.4) == "about 1 year"


def test_rated_tbw_setting_and_model_table(app):
    assert health.rated_tbw_bytes(app, "Samsung SSD 870 EVO 500GB") == (300 * health.TB, "model")
    assert health.rated_tbw_bytes(app, "Unknown SSD") == (None, "")
    apply_settings(app, {"SMART_RATED_TBW": "150"})
    assert health.rated_tbw_bytes(app, "Samsung SSD 870 EVO 500GB") == (150 * health.TB, "setting")


# ── Readings on the sim backend ──────────────────────────────────────────

def _docked(app, initialized_drive, name="Blue-1"):
    d = initialized_drive(name)
    drive_manager.poll(app)
    db.session.expire_all()
    return db.session.get(Drive, d.id)


def _sim_dir(app, drive) -> str:
    return os.path.join(app.config["SIM_DRIVE_ROOT"], drive.serial)


def _use(app, drive, name: str) -> None:
    with open(os.path.join(_sim_dir(app, drive), "smart"), "w") as fh:
        fh.write(name)


def test_insert_reads_registered_drives_only(app, initialized_drive, sim_drive):
    sim_drive("blank-1")
    sim_drive("foreign-1", label="DATA", fstype="ntfs")
    d = _docked(app, initialized_drive)
    assert health._pending == [(d.id, "insert")], "only the registered drive, not the blank/foreign disks"
    assert health.run_pending(app) == 1
    snap = DriveHealth.query.filter_by(drive_id=d.id).one()
    assert snap.trigger == "insert" and snap.verdict == "ok" and snap.power_cycles == 18
    db.session.expire_all()
    d = db.session.get(Drive, d.id)
    assert d.smart_verdict == "ok" and d.smart_wear_pct == 0 and d.smart_passed is True
    assert d.smart_summary == "healthy" and d.smart_checked_at is not None
    assert d.to_dict()["smart"]["verdict"] == "ok"


def test_smart_disabled_reads_nothing_automatically(app, initialized_drive):
    apply_settings(app, {"SMART_ENABLED": "false"})
    _docked(app, initialized_drive)
    assert health._pending == []
    assert health.daily(app) == 0


def test_after_sync_and_daily_are_queued(app, initialized_drive):
    d = _docked(app, initialized_drive)
    health.run_pending(app)
    job = jobs.submit("sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id})
    jobs._finish(job.id, "skipped", "nothing to copy")
    assert health._pending == [(d.id, "after_sync")]
    health._pending.clear()
    assert health.daily(app) == 1 and health._pending == [(d.id, "daily")]


def test_request_goes_through_the_scheduler(app, initialized_drive, monkeypatch):
    from app.services import scheduler
    calls = []
    monkeypatch.setattr(scheduler, "schedule_once", lambda a, run_at, fn, args: calls.append((fn, args)) or "id")
    d = _docked(app, initialized_drive)
    assert calls and calls[-1] == (health.auto_read, [app, d.id, "insert", 0])
    assert health._pending == []
    fn, args = calls[-1]
    fn(*args)
    assert DriveHealth.query.filter_by(drive_id=d.id, trigger="insert").count() == 1


def test_scheduler_installs_the_daily_reading(app):
    from app.services import scheduler
    s = scheduler.init_scheduler(app)
    try:
        runs = scheduler.next_runs()
        assert datetime.fromisoformat(runs["smart_daily"]).strftime("%H:%M") == "06:15"
        apply_settings(app, {"SMART_DAILY_TIME": "07:05"})
        scheduler.reschedule(app)
        assert datetime.fromisoformat(scheduler.next_runs()["smart_daily"]).strftime("%H:%M") == "07:05"
        apply_settings(app, {"SMART_ENABLED": "false"})
        scheduler.reschedule(app)
        assert scheduler.next_runs()["smart_daily"] is None
    finally:
        s.shutdown(wait=True)
        scheduler._scheduler = None


def test_daily_read_retries_while_a_job_runs(app, initialized_drive):
    d = _docked(app, initialized_drive)
    health._pending.clear()
    job = Job(kind="scrub", handler="scrub.run_scrub", drive_id=d.id, status="running")
    db.session.add(job)
    db.session.commit()
    jobs._current_job_id = job.id
    health.auto_read(app, d.id, "daily")
    assert DriveHealth.query.count() == 0
    assert health._pending == [(d.id, "daily")], "retried later (no scheduler here: queued)"
    health.auto_read(app, d.id, "after_sync")            # e.g. a scrub queued right after the sync
    assert (d.id, "after_sync") in health._pending


def test_degrading_then_failed_drive_events_alerts_take(app, initialized_drive):
    d = _docked(app, initialized_drive)
    health.run_pending(app)
    _use(app, d, "samsung_870evo_degrading")
    snap = health.read_drive(app, d.id, "manual")
    assert snap.verdict == "warn"
    codes = {e.code for e in Event.query.all()}
    assert {"SMART_MEDIA_RISING", "SMART_CRC_RISING", "SMART_HOT", "SMART_POWER_LOSS"} <= codes
    crc = Event.query.filter_by(code="SMART_CRC_RISING").one()
    assert crc.level == "WARNING" and "dock bay" in crc.message
    found = [a for a in alerts.collect(app) if "SMART" in a.short]
    assert len(found) == 1 and found[0].level == "warning" and not found[0].down

    # Same reading again: nothing new to report, but the verdict keeps the rise (7 days).
    n = Event.query.count()
    health._last_manual.clear()
    snap = health.read_drive(app, d.id, "manual")
    assert snap.verdict == "warn" and Event.query.count() == n

    _use(app, d, "samsung_870evo_failed")
    health._last_manual.clear()
    snap = health.read_drive(app, d.id, "manual")
    assert snap.verdict == "fail" and snap.passed is False
    ev = Event.query.filter_by(code="SMART_FAILED").one()
    assert ev.level == "ERROR" and "Replace this drive" in ev.message
    db.session.expire_all()
    d = db.session.get(Drive, d.id)
    found = [a for a in alerts.collect(app) if "SMART" in a.short]
    assert len(found) == 1 and found[0].level == "danger" and found[0].down
    from app.services import kuma
    ok, msg = kuma.health(app)
    assert not ok and "failing (SMART)" in msg

    st = take.suggest(app)
    assert st["drive"] is None
    assert any("SMART says this SSD is failing" in o["reason"] for o in st["others"])


def test_power_loss_matching_an_early_removal_counts(app, initialized_drive):
    d = _docked(app, initialized_drive)
    health.run_pending(app)
    r = fixture("samsung_870evo_healthy")
    attr(r, 235)["raw"]["value"] = 3
    d.unsafe_removal_at = datetime.utcnow()
    d.unsafe_removal_detail = "it was mounted and in use by job #4 (sync)"
    db.session.commit()
    with open(os.path.join(_sim_dir(app, d), "smart.json"), "w") as fh:
        json.dump({**r, "serial_number": d.serial}, fh)
    health._last_manual.clear()
    snap = health.read_drive(app, d.id, "manual")
    assert snap.verdict == "warn"
    ev = Event.query.filter_by(code="SMART_POWER_LOSS").one()
    assert ev.level == "WARNING" and "early removal" in ev.message


def test_read_failure_and_serial_mismatch(app, initialized_drive):
    d = _docked(app, initialized_drive)
    with open(os.path.join(_sim_dir(app, d), "smart_error"), "w") as fh:
        fh.write("bridge does not pass SMART commands")
    with pytest.raises(DriveError):
        health.read_drive(app, d.id, "manual")
    db.session.expire_all()
    assert "bridge does not pass" in db.session.get(Drive, d.id).smart_error
    assert Event.query.filter_by(code="SMART_READ_FAILED").count() == 1
    os.remove(os.path.join(_sim_dir(app, d), "smart_error"))
    with open(os.path.join(_sim_dir(app, d), "smart.json"), "w") as fh:
        json.dump(fixture("samsung_870evo_healthy"), fh)       # another disk's serial
    health._last_manual.clear()
    with pytest.raises(DriveError, match="serial"):
        health.read_drive(app, d.id, "manual")
    assert DriveHealth.query.count() == 0


# ── Retention ────────────────────────────────────────────────────────────

def test_trim_keeps_daily_for_two_years(app, initialized_drive):
    d = _docked(app, initialized_drive)
    now = datetime(2029, 6, 15, 12)
    blob = health.pack(fixture("samsung_870evo_healthy"))
    rows = []
    for days_ago in range(0, 1100, 1):
        for hour in (1, 9, 17):                          # three readings a day
            rows.append(DriveHealth(drive_id=d.id, taken_at=now - timedelta(days=days_ago, hours=hour),
                                    trigger="daily", verdict="ok", raw=blob))
    db.session.add_all(rows)
    db.session.commit()
    deleted = health.trim_snapshots(now)
    left = DriveHealth.query.filter_by(drive_id=d.id).all()
    recent = [r for r in left if r.taken_at >= now - timedelta(days=health.KEEP_ALL_DAYS)]
    daily = [r for r in left if now - timedelta(days=health.KEEP_DAILY_DAYS) <= r.taken_at
             < now - timedelta(days=health.KEEP_ALL_DAYS)]
    old = [r for r in left if r.taken_at < now - timedelta(days=health.KEEP_DAILY_DAYS)]
    assert len(recent) >= 3 * 29
    assert len({r.taken_at.date() for r in daily}) == len(daily), "one per day"
    assert len({(r.taken_at.year, r.taken_at.month) for r in old}) == len(old) <= 13, "one per month"
    assert deleted == 3300 - len(left)
    with_raw = [r for r in left if r.raw is not None]
    assert all(r.taken_at >= now - timedelta(days=health.KEEP_RAW_DAYS) for r in with_raw)
    assert health.trim_snapshots(now) == 0


# ── API ──────────────────────────────────────────────────────────────────

def test_api_read_history_selftest(app, client, initialized_drive):
    d = _docked(app, initialized_drive)
    health._pending.clear()
    r = client.get(f"/api/drives/{d.id}/health")
    assert r.status_code == 200 and r.json["latest"] is None and r.json["history"] == []
    r = client.post(f"/api/drives/{d.id}/health/read", json={}, headers=J)
    assert r.status_code == 200, r.json
    assert r.json["health"]["verdict"] == "ok" and r.json["summary"]["verdict"] == "ok"
    r = client.post(f"/api/drives/{d.id}/health/read", json={}, headers=J)
    assert r.status_code == 429, "a manual read a moment ago"

    # Two older readings make a forecast possible.
    for days, lbas in ((40, 1000), (20, LBAS_WRITTEN // 2)):
        db.session.add(DriveHealth(drive_id=d.id, taken_at=datetime.utcnow() - timedelta(days=days),
                                   trigger="daily", verdict="ok", wear_pct_used=0, tbw_bytes=lbas * 512,
                                   power_on_hours=1, temp_c=29))
    db.session.commit()
    h = client.get(f"/api/drives/{d.id}/health").json
    assert h["latest"]["model"] == "Samsung SSD 870 EVO 500GB" and len(h["latest"]["attributes"]) == 15
    assert h["latest"]["power_cycles"] == 18 and h["latest"]["bytes_written"] == LBAS_WRITTEN * 512
    assert len(h["history"]) == 3 and h["forecast"]["enough_history"]
    assert h["forecast"]["rated_tbw_bytes"] == 300 * health.TB and h["forecast"]["rated_source"] == "model"
    assert "years left" in h["forecast"]["text"]

    r = client.post(f"/api/drives/{d.id}/health/selftest", json={}, headers=J)
    assert r.status_code == 200 and "does not change any data" in r.json["message"]
    assert pathlib.Path(_sim_dir(app, d), ".selftest").read_text().strip() == "short"
    assert Event.query.filter_by(code="SMART_SELFTEST").count() == 1
    assert health._pending == [(d.id, "manual")], "the result is read afterwards"

    devs = client.get("/api/devices").json["devices"]
    assert devs[0]["smart"]["verdict"] == "ok" and devs[0]["drive"]["smart"]["wear_pct_used"] == 0


def test_api_refusals(app, client, initialized_drive, sim_drive):
    d = _docked(app, initialized_drive)
    assert client.get("/api/drives/999/health").status_code == 404
    assert client.post("/api/drives/999/health/read", json={}, headers=J).status_code == 404
    job = jobs.submit("scrub", "scrub.run_scrub", drive_id=d.id, params={"drive_id": d.id})
    r = client.post(f"/api/drives/{d.id}/health/selftest", json={}, headers=J)
    assert r.status_code == 409 and "job" in r.json["error"]
    job.status = "running"
    db.session.commit()
    r = client.post(f"/api/drives/{d.id}/health/read", json={}, headers=J)
    assert r.status_code == 409 and "not read during a job" in r.json["error"]
    job.status = "ok"
    db.session.commit()
    with open(os.path.join(_sim_dir(app, d), "smart_error"), "w") as fh:
        fh.write("no SMART through this bridge")
    r = client.post(f"/api/drives/{d.id}/health/read", json={}, headers=J)
    assert r.status_code == 502 and "no SMART through this bridge" in r.json["error"]

    os.rename(_sim_dir(app, d), os.path.join(app.config["SIM_DRIVE_ROOT"], ".gone"))
    drive_manager.poll(app)
    r = client.post(f"/api/drives/{d.id}/health/read", json={}, headers=J)
    assert r.status_code == 409 and "not in the dock" in r.json["error"]
    assert client.post("/api/devices/health/read", json={}, headers=J).status_code == 400


def test_api_any_dock_disk_can_be_read_manually(app, client, sim_drive):
    sim_drive("blank-1", smart="crucial_mx500")
    drive_manager.poll(app)
    assert health._pending == []
    r = client.post("/api/devices/health/read", json={"device_key": "blank-1"}, headers=J)
    assert r.status_code == 200, r.json
    assert r.json["health"]["verdict"] == "warn" and r.json["health"]["drive_id"] is None
    assert "waiting to be reallocated" in r.json["health"]["summary"]
    assert DriveHealth.query.count() == 0, "unregistered disks are not stored"
    dev = client.get("/api/devices").json["devices"][0]
    assert dev["smart"]["verdict"] == "warn" and dev["smart"]["wear_pct_used"] == 7
    r = client.post("/api/devices/health/read", json={"device_key": "nope"}, headers=J)
    assert r.status_code == 409


def test_drive_page_renders_health_card(app, client, initialized_drive):
    d = _docked(app, initialized_drive)
    health.run_pending(app)
    html = client.get(f"/drives/{d.id}").get_data(as_text=True)
    assert 'id="health-card"' in html and "Read SMART now" in html and "SMART OK" in html
    assert "js/health.js" in html
    assert "SMART OK" in client.get("/drives").get_data(as_text=True)
    assert "Drive health" in client.get("/settings").get_data(as_text=True)


def test_settings_are_web_editable(client):
    r = client.put("/api/settings", json={"SMART_TEMP_WARN_C": 55, "SMART_DAILY_TIME": "05:40",
                                          "SMART_WEAR_WARN_PCT": 70, "SMART_RATED_TBW": 600,
                                          "SMART_ENABLED": False}, headers=J)
    assert r.status_code == 200, r.json
    r = client.put("/api/settings", json={"SMART_WEAR_WARN_PCT": 100}, headers=J)
    assert r.status_code == 400


# ── Backends ─────────────────────────────────────────────────────────────

def _dev(path: str, serial: str = "x") -> DeviceInfo:
    return DeviceInfo(key=serial, dev_path=path, part_path=None, serial=serial, model="", size_bytes=1,
                      fs_type=None, fs_label=None, fs_uuid=None, mountpoint=None, bay=None)


def test_linux_smart_argv_is_strict():
    assert LinuxBackend.smart_argv(_dev("/dev/sdc")) == ["smart", "/dev/sdc"]
    assert LinuxBackend.smart_argv(_dev("/dev/sdc"), selftest=True) == ["smart-test", "/dev/sdc", "short"]
    for bad in ("/dev/sdc1", "/dev/../sda", "sdc", "/dev/sdc;reboot", ""):
        with pytest.raises(DriveError):
            LinuxBackend.smart_argv(_dev(bad))


def test_sim_backend_fixtures(tmp_path):
    root = tmp_path / "sim"
    (root / "d1").mkdir(parents=True)
    be = SimBackend(str(root))
    dev = be.find("d1")
    assert be.smart_report(dev)["serial_number"] == "d1"
    (root / "d1" / "smart").write_text("nvme\n")
    assert "nvme_smart_health_information_log" in be.smart_report(dev)
    (root / "d1" / "smart").write_text("../../etc/passwd")
    with pytest.raises(DriveError, match="invalid SMART fixture"):
        be.smart_report(dev)
    report = copy.deepcopy(fixture("kingston_a400"))
    (root / "d1" / "smart.json").write_text(json.dumps(report))
    assert be.smart_report(dev)["serial_number"] == "50026B7380000001", "smart.json is used verbatim"
    with pytest.raises(DriveError):
        be.smart_selftest(dev, "long")


# ── The helper's smart verbs (fake smartctl) ─────────────────────────────

@pytest.fixture
def shelper(ihelper):  # noqa: F811
    """ihelper plus a fake smartctl: logs its arguments; prints FAKE_SMART_JSON (or
    FAKE_SMART_JSON_PLAIN without -d); FAKE_SAT_FAIL=1 makes '-d sat' fail to open."""
    fake = ihelper.tmp / "fakebin" / "smartctl"
    fake.write_text(f"""#!/bin/bash
echo "$*" >> {ihelper.tmp}/smartctl.log
[[ -n "$FAKE_SMART_SLEEP" ]] && sleep "$FAKE_SMART_SLEEP"
if [[ "$*" == *"-t "* ]]; then
  [[ -n "$FAKE_SWAP_SERIAL" ]] && echo "OTHER-DISK" > "$FAKE_SERIAL_FILE"
  [[ -n "$FAKE_TEST_BUSY" ]] && {{ echo "Can't start self-test without aborting current test (90% remaining)"; exit 4; }}
  echo "Please wait 2 minutes for test to complete."; exit 0
fi
if [[ "$*" == *"-d sat"* && -n "$FAKE_SAT_FAIL" ]]; then echo '{{"smartctl": {{"exit_status": 2}}}}'; exit 2; fi
if [[ "$*" != *"-d sat"* && -n "$FAKE_SMART_JSON_PLAIN" ]]; then cat "$FAKE_SMART_JSON_PLAIN"; exit 0; fi
cat "${{FAKE_SMART_JSON:-/dev/null}}"
exit "${{FAKE_SMART_RC:-0}}"
""")
    fake.chmod(0o755)
    healthy = ihelper.tmp / "healthy.json"
    healthy.write_text(json.dumps(fixture("samsung_870evo_healthy")))
    ihelper.smart_log = ihelper.tmp / "smartctl.log"
    ihelper.healthy = str(healthy)
    return ihelper


def _smart_calls(h) -> list[str]:
    return h.smart_log.read_text().splitlines() if h.smart_log.exists() else []


def test_helper_smart_reads_json_read_only(shelper):
    r = shelper("smart", "/dev/sdz", extra={"FAKE_SMART_JSON": shelper.healthy})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["model_name"] == "Samsung SSD 870 EVO 500GB"
    assert _smart_calls(shelper) == ["-x -j -d sat /dev/sdz"]
    # A failing drive makes smartctl exit with bits 3+ set: still a report.
    r = shelper("smart", "/dev/sdz", extra={"FAKE_SMART_JSON": shelper.healthy, "FAKE_SMART_RC": "216"})
    assert r.returncode == 0 and json.loads(r.stdout)["serial_number"] == "S7EWNS0L000001X"
    for call in _smart_calls(shelper):
        assert "-t" not in call.split() and "-s" not in call.split() and "--set" not in call


def test_helper_smart_retries_without_sat(shelper):
    nv = shelper.tmp / "nvme.json"
    nv.write_text(json.dumps(fixture("nvme")))
    r = shelper("smart", "/dev/sdz", extra={"FAKE_SAT_FAIL": "1", "FAKE_SMART_JSON_PLAIN": str(nv)})
    assert r.returncode == 0, r.stderr
    assert "nvme_smart_health_information_log" in json.loads(r.stdout)
    assert _smart_calls(shelper) == ["-x -j -d sat /dev/sdz", "-x -j /dev/sdz"]


def test_helper_smart_validates_like_identify(shelper):
    ok = {"FAKE_SMART_JSON": shelper.healthy}
    for args, why in ((["smart", "/dev/sdz1"], "invalid disk"), (["smart", "/dev/../sdz"], "invalid disk"),
                      (["smart", "sdz"], "invalid disk"), (["smart", "/dev/sdy"], "not a block device"),
                      (["smart"], "usage"), (["smart", "/dev/sdz", "x"], "usage"),
                      (["smart-test", "/dev/sdz", "long"], "only a short self-test"),
                      (["smart-test", "/dev/sdz"], "usage")):
        r = shelper(*args, extra=ok)
        assert r.returncode != 0 and why in r.stderr, (args, r.stderr)
    r = shelper("smart", "/dev/sdz", extra={**ok, "FAKE_TRAN": "sata"})
    assert r.returncode != 0 and "not a USB disk" in r.stderr
    r = shelper("smart", "/dev/sdz", extra={**ok, "FAKE_SYSTEM_DISK": "sdz"})
    assert r.returncode != 0 and "backs a system filesystem" in r.stderr
    r = shelper("smart", "/dev/sdz", extra={**ok, "FAKE_TYPE": "part"})
    assert r.returncode != 0 and "is not a disk" in r.stderr
    assert _smart_calls(shelper) == [], "smartctl never ran for a refused disk"


def test_helper_smart_test_short_only(shelper):
    r = shelper("smart-test", "/dev/sdz", "short")
    assert r.returncode == 0, r.stderr
    assert "short self-test started" in r.stdout
    assert _smart_calls(shelper) == ["-t short -d sat /dev/sdz"]
    r = shelper("smart-test", "/dev/sdz", "short", extra={"FAKE_TEST_BUSY": "1"})
    assert r.returncode != 0 and "without aborting current test" in r.stderr


def test_helper_smart_is_time_limited(shelper):
    script = shelper.tmp / "helper"
    script.write_text(script.read_text().replace("readonly SMART_TIMEOUT=60", "readonly SMART_TIMEOUT=1", 1))
    t0 = time.monotonic()
    r = shelper("smart", "/dev/sdz", extra={"FAKE_SMART_JSON": shelper.healthy, "FAKE_SMART_SLEEP": "20"})
    assert r.returncode != 0 and "did not answer within 1 s" in r.stderr
    assert time.monotonic() - t0 < 10


def test_helper_smart_waits_briefly_for_the_lock(shelper):
    holder = subprocess.Popen(["flock", str(shelper.tmp / "lock"), "sleep", "8"])
    try:
        time.sleep(0.3)
        t0 = time.monotonic()
        r = shelper("smart", "/dev/sdz", extra={"FAKE_SMART_JSON": shelper.healthy})
        assert r.returncode == 75 and "try again in a minute" in r.stderr, "75: busy, nothing done"
        assert time.monotonic() - t0 < 6
    finally:
        holder.terminate()
        holder.wait()


def test_helper_documents_the_verbs():
    from conftest import ROOT
    text = pathlib.Path(ROOT, "deploy", "321backup-helper").read_text()
    assert "smart <disk>" in text and "smart-test <disk> short" in text and "non-destructive" in text
    install = pathlib.Path(ROOT, "install.sh").read_text()
    assert "smartctl" in install and "smartmontools" in install
    subprocess.run(["bash", "-n", os.path.join(ROOT, "install.sh")], check=True)


# ── Review fixes ─────────────────────────────────────────────────────────

def test_wear_is_found_by_attribute_name_not_id():
    """233 is the wear indicator on Intel, but Flash_Writes_GiB on Phison (Kingston) and
    NAND_GB_Written_TLC on SanDisk/WD, whose VALUE stays 100."""
    ka = health.parse(fixture("kingston_a400"))
    assert attr(fixture("kingston_a400"), 233)["name"] == "Flash_Writes_GiB"
    assert ka["wear_pct_used"] == 4 and "231 SSD_Life_Left" in ka["wear_source"]
    wd = {"ata_smart_attributes": {"table": [
        {"id": 233, "name": "NAND_GB_Written_TLC", "value": 100, "raw": {"value": 9000}},
        {"id": 230, "name": "Media_Wearout_Indicator", "value": 100, "raw": {"value": 0}},
        {"id": 169, "name": "Remaining_Lifetime_Perc", "value": 88, "raw": {"value": 88}}]}}
    assert health.parse(wd)["wear_pct_used"] == 12
    intel = {"ata_smart_attributes": {"table": [
        {"id": 233, "name": "Media_Wearout_Indicator", "value": 91, "raw": {"value": 0}}]}}
    assert health.parse(intel)["wear_pct_used"] == 9
    unknown = {"ata_smart_attributes": {"table": [
        {"id": 231, "name": "Temperature_Celsius", "value": 40, "raw": {"value": 40}}]}}
    assert health.parse(unknown)["wear_pct_used"] is None, "an id alone is not enough"


def test_huge_counters_are_not_reported_and_the_reading_is_stored(app, client, initialized_drive):
    d = _docked(app, initialized_drive)
    health.run_pending(app)
    r = fixture("samsung_870evo_healthy")
    attr(r, 187)["raw"]["value"] = 2 ** 70                 # firmware garbage / 128-bit counter
    attr(r, 241)["raw"]["value"] = 2 ** 60                 # x 512 bytes overflows 64 bits
    r.pop("ata_device_statistics", None)
    with open(os.path.join(_sim_dir(app, d), "smart.json"), "w") as fh:
        json.dump({**r, "serial_number": d.serial}, fh)
    s = health.parse(r)
    assert s["uncorrectable"] is None and s["bytes_written"] is None
    health._last_manual.clear()
    resp = client.post(f"/api/drives/{d.id}/health/read", headers=J)
    assert resp.status_code == 200, resp.data[:300]
    snap = DriveHealth.query.order_by(DriveHealth.id.desc()).first()
    assert snap.uncorrectable is None and snap.tbw_bytes is None and snap.power_cycles == 18


def test_history_of_another_ssd_does_not_count(app, initialized_drive):
    """A Drive pointed at a new SSD (a clone accepted on the dashboard) starts a fresh
    SMART history: no "rises" against the old SSD, no forecast from its wear."""
    d = _docked(app, initialized_drive)
    old_t = datetime.utcnow() - timedelta(days=300)
    for i, wear in enumerate((80, 85, 90)):
        db.session.add(DriveHealth(drive_id=d.id, serial="OLDSSD0001", taken_at=old_t + timedelta(days=100 * i),
                                   trigger="daily", verdict="warn", wear_pct_used=wear, tbw_bytes=10 ** 14,
                                   crc_errors=0, unsafe_shutdowns=0, problems="[]"))
    db.session.commit()
    r = fixture("samsung_870evo_healthy")
    attr(r, 199)["raw"]["value"] = 3                          # a new SSD with 3 CRC errors from the factory
    attr(r, 235)["raw"]["value"] = 38
    snap = health.record(app, d, {**r, "serial_number": d.serial}, "insert")
    assert snap.verdict == "ok" and snap.serial == health._norm_serial(d.serial)
    codes = {e.code for e in Event.query.all()}
    assert "SMART_CRC_RISING" not in codes and "SMART_POWER_LOSS" not in codes
    h = health.history(app, d)
    assert h["count"] == 1 and h["forecast"]["text"].startswith("Not enough history yet")
    # Clearing the summary when the serial changes (accept_device).
    health.forget_summary(d)
    assert d.smart_verdict is None and d.smart_checked_at is None


def test_lock_busy_is_retried_not_a_failure(app, initialized_drive, monkeypatch):
    from app.services.drives.base import DriveBusyError
    d = _docked(app, initialized_drive)
    health._pending.clear()

    def busy(self, dev):
        raise DriveBusyError("the helper is busy with another drive operation; try again later")
    monkeypatch.setattr(SimBackend, "smart_report", busy)
    for trig in ("insert", "daily", "after_sync"):
        health.auto_read(app, d.id, trig)
    assert sorted(health._pending) == sorted([(d.id, "insert"), (d.id, "daily"), (d.id, "after_sync")])
    db.session.expire_all()
    assert db.session.get(Drive, d.id).smart_error is None
    assert Event.query.filter_by(code="SMART_READ_FAILED").count() == 0
    with pytest.raises(health.HealthError) as ei:
        health.read_drive(app, d.id, "manual")
    assert ei.value.code == 429 and ei.value.retry
    # The Linux backend maps the helper's exit code 75 to DriveBusyError.
    lb = LinuxBackend()
    monkeypatch.setattr(lb, "_run", lambda argv, timeout: subprocess.CompletedProcess(
        argv, 75, "", "321backup-helper: another drive operation (mount, check or initialize) is running"))
    with pytest.raises(DriveBusyError):
        lb.smart_report(_dev("/dev/sdz"))
    monkeypatch.setattr(lb, "_run", lambda argv, timeout: subprocess.CompletedProcess(argv, 1, "", "boom"))
    with pytest.raises(DriveError) as ei2:
        lb.smart_report(_dev("/dev/sdz"))
    assert not isinstance(ei2.value, DriveBusyError)


def test_automatic_reads_wait_while_another_drive_has_a_job(app, initialized_drive):
    a = _docked(app, initialized_drive, "Blue-1")
    b = _docked(app, initialized_drive, "Blue-2")
    health._pending.clear()
    job = Job(kind="sync", handler="sync.run_sync", drive_id=b.id, status="running")
    db.session.add(job)
    db.session.commit()
    health.auto_read(app, a.id, "after_sync")
    assert DriveHealth.query.filter_by(drive_id=a.id).count() == 0
    assert health._pending == [(a.id, "after_sync")], "tried again later"
    # A manual read of the idle drive is still allowed (the person asked for it).
    assert health.read_drive(app, a.id, "manual").verdict == "ok"


def test_mount_waits_for_a_running_smart_read(app, initialized_drive, monkeypatch):
    import threading
    d = _docked(app, initialized_drive)
    key = health._device_of(d)["key"]
    health._claim(key, False, d.id)
    assert health.drive_being_read(d.id)
    threading.Timer(0.5, health._release, args=(key,)).start()
    t0 = time.monotonic()
    drive_manager._wait_for_smart_read(d)
    assert 0.3 < time.monotonic() - t0 < 5 and not health.drive_being_read(d.id)
    health._claim(key, False, d.id)
    try:
        with pytest.raises(DriveError, match="did not finish"):
            drive_manager._wait_for_smart_read(d, timeout=0.3)
    finally:
        health._release(key)
    # A read that claimed the drive re-checks: a mount reserved in between wins.
    calls = iter([None, "Blue-1 is mounted right now; try again when it shows SAFE TO REMOVE"])
    monkeypatch.setattr(health, "busy_reason", lambda drive: next(calls))
    with pytest.raises(health.HealthError, match="mounted"):
        health.read_drive(app, d.id, "manual")
    assert not health.drive_being_read(d.id)


def test_forecast_does_not_extrapolate_a_single_wear_step():
    days = [0, 4, 8]
    # 0 → 1 % within 8 days, ~3 GB/day against 300 TB rated.
    fc = health.forecast(_hist(days, [0, 0, 1], [0, 12e9, 24e9]), 300 * health.TB, now=datetime(2026, 1, 9))
    assert fc["wear"]["rough"] and fc["years_left"] > 50
    assert "too little to extrapolate" in fc["text"]
    fc = health.forecast(_hist(days, [0, 0, 1], [0, 12e9, 24e9]), None, now=datetime(2026, 1, 9))
    assert fc["text"].startswith("Roughly") and "first estimate" in fc["text"]
    fc = health.forecast(_hist([0, 50, 100], [0, 1, 2], [0, 1e9, 2e9]), 300 * health.TB, now=datetime(2026, 4, 11))
    assert not fc["wear"].get("rough") and fc["years_left"] < 20, "two steps: trusted"


def test_power_loss_of_an_idle_drive_is_an_info_event(app, initialized_drive):
    d = _docked(app, initialized_drive)
    health.run_pending(app)
    r = fixture("samsung_870evo_healthy")
    attr(r, 235)["raw"]["value"] = 3
    with open(os.path.join(_sim_dir(app, d), "smart.json"), "w") as fh:
        json.dump({**r, "serial_number": d.serial}, fh)
    health._last_manual.clear()
    assert health.read_drive(app, d.id, "manual").verdict == "ok"
    ev = Event.query.filter_by(code="SMART_POWER_LOSS").one()
    assert ev.level == "INFO" and "pulled while powered?" in ev.message


def test_temperature_warning_has_hysteresis_and_problems_name_the_reference():
    hot = {p["code"] for p in health.analyze(dict(_healthy(), temp_c=59), prev={"temp_c": 63})}
    assert "SMART_HOT" in hot, "stays hot until 3 degrees below the limit"
    assert "SMART_HOT" not in {p["code"] for p in health.analyze(dict(_healthy(), temp_c=57), prev={"temp_c": 63})}
    assert "SMART_HOT" not in {p["code"] for p in health.analyze(dict(_healthy(), temp_c=59), prev={"temp_c": 50})}
    cur = dict(_healthy(), crc_errors=5)
    p = health.analyze(cur, dict(_healthy(), crc_errors=1), since="since 2026-11-25")
    assert "since 2026-11-25" in p[0]["message"]


def test_smart_turned_off_hides_stale_verdicts(app, initialized_drive):
    d = _docked(app, initialized_drive)
    health.run_pending(app)
    db.session.expire_all()
    assert db.session.get(Drive, d.id).to_dict()["smart"]["verdict"] == "ok"
    apply_settings(app, {"SMART_ENABLED": "false"})
    sm = db.session.get(Drive, d.id).to_dict()["smart"]
    assert sm["verdict"] is None and sm["off"] and "off" in sm["summary"]


def test_linux_run_stops_the_helper_on_a_timeout(tmp_path):
    """A timeout sends SIGTERM first (sudo passes it on to the helper), not only SIGKILL."""
    mark = tmp_path / "got-term"
    lb = LinuxBackend()
    t0 = time.monotonic()
    with pytest.raises(DriveError, match="timed out"):
        lb._run(["bash", "-c", f"trap 'echo term > {mark}; exit 0' TERM; sleep 30 & wait"], timeout=1)
    assert time.monotonic() - t0 < 8
    assert mark.read_text().strip() == "term"
    from app.services.drives import linux
    assert linux.SMART_TIMEOUT >= 3 + 2 * (60 + 5) + 5, "longer than the helper's worst case"


def test_helper_smart_refuses_a_mounted_disk(shelper):
    flag = shelper.tmp / "mounted"
    flag.write_text("1")
    r = shelper("smart", "/dev/sdz", extra={"FAKE_SMART_JSON": shelper.healthy, "FAKE_MOUNTED": str(flag)})
    assert r.returncode != 0 and "is mounted" in r.stderr
    r = shelper("smart-test", "/dev/sdz", "short", extra={"FAKE_MOUNTED": str(flag)})
    assert r.returncode != 0 and "is mounted" in r.stderr
    assert _smart_calls(shelper) == []


def test_helper_smart_test_checks_the_disk_again_afterwards(shelper):
    serial = shelper.tmp / "serial"
    serial.write_text("S7EWNS0L000001X\n")
    r = shelper("smart-test", "/dev/sdz", "short", extra={"FAKE_SERIAL_FILE": str(serial), "FAKE_SWAP_SERIAL": "1"})
    assert r.returncode != 0 and "changed while the self-test was started" in r.stderr
    serial.write_text("S7EWNS0L000001X\n")
    r = shelper("smart-test", "/dev/sdz", "short", extra={"FAKE_SERIAL_FILE": str(serial)})
    assert r.returncode == 0, r.stderr


def test_first_reading_after_initialize_waits_for_the_dock_check(app, initialized_drive):
    """Right after initialize the dock check has not listed the new drive yet: the reading
    is tried again shortly (it used to be skipped, leaving the drive without a baseline)."""
    d = initialized_drive("Blue-1")
    assert health._pending == [(d.id, "insert")]
    health._pending.clear()
    health.auto_read(app, d.id, "insert")
    assert DriveHealth.query.count() == 0 and health._pending == [(d.id, "insert")], "retried, not dropped"
    drive_manager.poll(app)
    assert health.run_pending(app) >= 1
    assert DriveHealth.query.filter_by(drive_id=d.id, trigger="insert").count() == 1


def test_not_listed_retry_is_short(app, initialized_drive, monkeypatch):
    calls = []
    monkeypatch.setattr(health, "_schedule", lambda a, did, trig, delay_seconds=0, attempt=0:
                        calls.append((trig, delay_seconds, attempt)) or True)
    d = initialized_drive("Blue-1")
    calls.clear()
    health.auto_read(app, d.id, "insert")
    assert calls == [("insert", health.NOT_LISTED_RETRY_SECONDS, 1)]
