"""Source check job against real dump folders under SOURCE_ROOT."""
import json
import os
from datetime import timedelta

from app.models import SourceNight
from app.services import source
from conftest import TODAY, apply_settings, job_log, run_job


def flip_byte(path, offset):
    with open(path, "r+b") as fh:
        fh.seek(offset)
        b = fh.read(1)
        fh.seek(offset)
        fh.write(bytes([b[0] ^ 0xFF]))


def check(app, **params):
    return run_job(app, "source_check", "source.run_source_check", params=params)


def row(n):
    return SourceNight.query.filter_by(night=n).one()


def test_valid_nights_and_catalog(app, nights):
    days = nights.days(3)
    nights.add(TODAY + timedelta(days=1), script_sums=True)        # script wrote SHA256SUMS
    job = check(app)
    assert job.status == "ok", job_log(job)
    assert "4 valid" in job.summary and "4 eligible" in job.summary
    r = row(days[-1])
    assert r.valid and r.present and r.log_status == "done" and r.sums_origin == "app"
    assert r.database_list == ["ProductionDatabase", "wikijs"], "survives the cancel checks (not expired)"
    assert r.checked_at is not None
    det = r.detail_dict
    assert set(det["sums"]) == {"globals.sql", "ProductionDatabase.dump", "wikijs.dump"}
    assert det["toc"]["ProductionDatabase"]["table_count"] == 4
    assert row(TODAY + timedelta(days=1)).sums_origin == "script"
    assert not os.path.exists(os.path.join(app.config["SOURCE_ROOT"], days[0].isoformat(), "SHA256SUMS")), \
        "the app never writes into SOURCE_ROOT"
    assert [n.night for n in source.eligible_nights(app)] == sorted(
        days + [TODAY + timedelta(days=1)], reverse=True)


def test_truncated_dump_is_invalid(app, nights):
    good, bad = nights.days(2)
    dump = os.path.join(app.config["SOURCE_ROOT"], bad.isoformat(), "ProductionDatabase.dump")
    size = os.path.getsize(dump)
    with open(dump, "r+b") as fh:
        fh.truncate(size * 2 // 3)
    job = check(app)
    assert job.status == "warning", job_log(job)
    r = row(bad)
    assert not r.valid
    assert any("ProductionDatabase.dump" in p for p in r.detail_dict["problems"])
    assert row(good).valid
    assert [n.night for n in source.eligible_nights(app)] == [good]


def test_script_sums_mismatch_and_missing_globals(app, nights):
    a, b = nights.days(2, script_sums=True)
    flip_byte(os.path.join(app.config["SOURCE_ROOT"], a.isoformat(), "wikijs.dump"), 100)
    os.remove(os.path.join(app.config["SOURCE_ROOT"], b.isoformat(), "globals.sql"))
    check(app)
    pa, pb = row(a).detail_dict["problems"], row(b).detail_dict["problems"]
    assert "SHA256SUMS: hash mismatch: wikijs.dump" in pa, pa
    assert any("globals.sql missing" in p for p in pb), pb
    assert source.eligible_nights(app) == []


def test_log_error_makes_night_ineligible(app, nights):
    ok_night = TODAY - timedelta(days=1)
    nights.add(ok_night)
    nights.add(TODAY, status="failed")
    job = check(app)
    assert job.status == "ok", job_log(job)
    r = row(TODAY)
    assert r.valid and r.log_status == "failed"
    assert "refresh log reports an ERROR" in " ".join(r.detail_dict["warnings"])
    assert [n.night for n in source.eligible_nights(app)] == [ok_night]
    apply_settings(app, {"REQUIRE_REFRESH_DONE": "false"})
    assert [n.night for n in source.eligible_nights(app)] == [TODAY, ok_night]


def test_running_night_and_rerun(app, nights):
    nights.add(TODAY, status="running")
    check(app)
    r = row(TODAY)
    assert not r.valid and "refresh still running" in r.detail_dict["problems"]
    # The run finishes: re-checked automatically because the log status changed.
    nights.runs[-1] = (TODAY, "done")
    nights.write_log()
    check(app)
    r = row(TODAY)
    assert r.valid and r.log_status == "done"


def test_unknown_log_and_missing_log(app, nights):
    nights.add(TODAY)
    os.remove(app.config["REFRESH_LOG"])
    job = check(app)
    assert job.status == "ok"
    r = row(TODAY)
    assert r.log_status == "unknown" and r.valid
    assert source.eligible_nights(app) == []


def test_vanished_folder_and_unchanged_not_rechecked(app, nights):
    import shutil
    a, b = nights.days(2)
    check(app)
    first_checked = row(b).checked_at
    check(app)
    assert row(b).checked_at == first_checked, "unchanged folders are not hashed again"
    shutil.rmtree(os.path.join(app.config["SOURCE_ROOT"], a.isoformat()))
    check(app)
    assert row(a).present is False
    assert [n.night for n in source.eligible_nights(app)] == [b]
    forced = check(app, night=b.isoformat(), force=True)
    assert forced.status == "ok" and row(b).checked_at > first_checked


def test_missing_source_root(app):
    apply_settings(app, {"SOURCE_ROOT": app.config["SOURCE_ROOT"] + "-missing"})
    job = check(app)
    assert job.status == "warning"
    assert "does not exist" in job_log(job)


def test_detail_json_is_serializable(app, nights):
    nights.add(TODAY)
    check(app)
    assert json.loads(row(TODAY).detail)["problems"] == []


def _cancel_while_hashing(monkeypatch):
    """Make the next hash of a file look like the user pressed Cancel mid-check."""
    from app.services import integrity, jobs

    def cancelled(*_a, **_k):
        jobs._cancel_flags.add(jobs.current_job_id())
        raise jobs.JobCancelled("cancelled by user")
    monkeypatch.setattr(integrity, "sha256_file", cancelled)


def test_interrupted_check_is_redone_next_scan(app, nights, monkeypatch):
    """A check cancelled (or killed) half way must not leave the night looking checked."""
    from app import db
    from app.services import integrity
    (n,) = nights.days(1)
    real = integrity.sha256_file
    _cancel_while_hashing(monkeypatch)
    job = check(app)
    assert job.status == "cancelled", job_log(job)
    monkeypatch.setattr(integrity, "sha256_file", real)
    db.session.expire_all()
    assert row(n).checked_at is None and not row(n).valid

    job = check(app)
    assert job.status == "ok", job_log(job)
    db.session.expire_all()
    assert row(n).valid and row(n).checked_at is not None
    assert [x.night for x in source.eligible_nights(app)] == [n]


def test_interrupted_recheck_of_changed_night_is_not_valid(app, nights, monkeypatch):
    """A valid night whose folder changed must not stay valid with the old sums when its
    re-check is interrupted."""
    from app import db
    from app.services import integrity
    (n,) = nights.days(1)
    assert check(app).status == "ok"
    extra = os.path.join(app.config["SOURCE_ROOT"], n.isoformat(), "notes.txt")
    with open(extra, "w") as fh:
        fh.write("re-run\n")
    real = integrity.sha256_file
    _cancel_while_hashing(monkeypatch)
    assert check(app).status == "cancelled"
    monkeypatch.setattr(integrity, "sha256_file", real)
    db.session.expire_all()
    assert not row(n).valid and row(n).checked_at is None
    assert source.eligible_nights(app) == []
    assert check(app).status == "ok"
    db.session.expire_all()
    assert row(n).valid and "notes.txt" in row(n).detail_dict["sums"]
