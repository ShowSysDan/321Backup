"""Verify restore and recovery restore against the real PostgreSQL 16 test cluster."""
import pathlib
import os
from datetime import timedelta

import pytest

from app import db
from app.models import DriveNight, VerifyResult
from app.services import pgtools, restore
from conftest import TODAY, apply_settings, job_log, run_job


def verify(app, **params):
    return run_job(app, "verify_restore", "restore.run_verify_restore", params=params)


def recover(app, **params):
    base = {"source": "headset", "night": TODAY.isoformat(), "drive_id": None, "databases": None,
            "mode": "suffix", "include_globals": False, "hold": False}
    base.update(params)
    return run_job(app, "restore", "restore.run_restore", params=base)


def dbs(app):
    return set(pgtools.list_databases(app))


@pytest.fixture
def synced(pg_app, nights, initialized_drive):
    nights.add(TODAY)
    drive = initialized_drive("Blue-1")
    job = run_job(pg_app, "sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id})
    assert job.status == "ok", job_log(job)
    return drive


def results(job):
    return {r.database: r for r in VerifyResult.query.filter_by(job_id=job.id).all()}


def test_verify_side_by_side_ok(pg_app, synced):
    job = verify(pg_app)
    assert job.status == "ok", job_log(job)
    assert "2 ok, 0 warning, 0 failed" in job.summary
    assert job.drive_id == synced.id and job.night == TODAY, "the job records what it restored"
    res = results(job)
    assert set(res) == {"ProductionDatabase", "wikijs"}
    p = res["ProductionDatabase"]
    assert p.ok and p.restored_name == "ProductionDatabase_321verify" and p.reference_name == "ProductionDatabase"
    assert p.tables_expected == 4 and p.tables_restored == 4 and p.tables_reference == 4
    assert p.rows_restored == p.rows_reference == 300 + 20 + 715
    assert not {"ProductionDatabase_321verify", "wikijs_321verify"} & dbs(pg_app), "verify dbs dropped"


def test_verify_keep_dbs(pg_app, synced):
    apply_settings(pg_app, {"VERIFY_KEEP_DBS": "true"})
    try:
        assert verify(pg_app).status == "ok"
        assert "wikijs_321verify" in dbs(pg_app)
    finally:
        for name in ("ProductionDatabase_321verify", "wikijs_321verify"):
            restore.drop_database(pg_app, name)


def test_verify_detects_changed_reference(pg_app, synced, live_dbs):
    live_dbs.psql("ProductionDatabase", 'DELETE FROM theater321."Ticket Sales" WHERE id <= 25;')
    job = verify(pg_app)
    assert job.status == "warning", job_log(job)
    r = results(job)["ProductionDatabase"]
    assert not r.ok
    mm = r.to_dict()["mismatches"]
    assert any(m["table"].endswith("Ticket Sales") and m["issue"] == "row count"
               and m["restored"] == 715 and m["reference"] == 690 for m in mm), mm
    assert results(job)["wikijs"].ok


def test_verify_fails_when_reference_table_missing_rows_restore(pg_app, synced, live_dbs):
    # The dump has data, the live copy table is empty → still only a difference in the
    # reference; but a table *missing* from the restore is a failure (checked via compare()).
    toc = pgtools.toc(pg_app, os.path.join(pg_app.config["SOURCE_ROOT"], TODAY.isoformat(), "wikijs.dump"))
    live_dbs.psql("wikijs", 'DROP TABLE "pageHistory";')
    cmp = restore.compare(pg_app, "wikijs", None, toc, count_rows=True)
    assert cmp["severity"] == "failed" and any("pageHistory" in t for t in cmp["missing_tables"])


def test_verify_replace_mode(pg_app, synced, live_dbs):
    apply_settings(pg_app, {"VERIFY_MODE": "replace"})
    live_dbs.psql("wikijs", 'DELETE FROM "pageHistory"; DELETE FROM pages WHERE id > 100;')  # restore replaces it
    job = verify(pg_app)
    assert job.status == "ok", job_log(job)
    r = results(job)["wikijs"]
    assert r.restored_name == "wikijs" and r.reference_name is None
    assert int(pgtools.run_sql(pg_app, "wikijs", "SELECT count(*) FROM pages")[0][0]) == 120
    restore.set_hold(pg_app, True, "recovery")
    try:
        assert verify(pg_app).status == "skipped", "never overwrite the test copy while held"
    finally:
        restore.set_hold(pg_app, False)


def test_verify_too_old_and_no_drive(pg_app, nights, initialized_drive):
    old = TODAY - timedelta(days=3)
    nights.add(old)
    drive = initialized_drive("Blue-1")
    assert run_job(pg_app, "sync", "sync.run_sync", drive_id=drive.id,
                   params={"drive_id": drive.id}).status == "ok"
    job = verify(pg_app)
    assert job.status == "skipped" and "old" in job.summary
    # an explicit night is not age-checked
    assert verify(pg_app, night=old.isoformat(), drive_id=drive.id).status == "ok"
    drive.present = False
    db.session.commit()
    job = verify(pg_app)
    assert job.status == "skipped" and "no SSD in the dock" in job.summary, "R6: not a failure"


def test_verify_refuses_corrupt_drive_copy(pg_app, synced):
    dump = os.path.join(pg_app.config["SIM_DRIVE_ROOT"], "blue-1", "fs", "321backup", "nights",
                        TODAY.isoformat(), "wikijs.dump")
    with open(dump, "r+b") as fh:
        fh.seek(300)
        b = fh.read(1)
        fh.seek(300)
        fh.write(bytes([b[0] ^ 0xFF]))
    job = verify(pg_app)
    assert job.status == "failed", job_log(job)
    db.session.expire_all()
    assert DriveNight.query.filter_by(drive_id=synced.id).one().status == "corrupt"


def test_restore_suffix_from_headset_with_hold(pg_app, nights):
    nights.add(TODAY)
    target = f"ProductionDatabase_r{TODAY:%Y%m%d}"
    try:
        job = recover(pg_app, databases=["ProductionDatabase"], include_globals=True, hold=True)
        assert job.status == "warning", job_log(job)       # hold set but the script is not patched
        assert target in dbs(pg_app) and f"wikijs_r{TODAY:%Y%m%d}" not in dbs(pg_app)
        n = pgtools.run_sql(pg_app, target, 'SELECT count(*) FROM theater321."Ticket Sales"')[0][0]
        assert int(n) == 715
        hs = restore.hold_status(pg_app)
        assert hs["on"] and "recovery restore" in hs["reason"] and hs["since"].endswith("Z")
        assert os.path.exists(pg_app.config["HOLD_FLAG_PATH"])
        restore.set_hold(pg_app, False)
        assert not restore.hold_status(pg_app)["on"]
        assert not os.path.exists(pg_app.config["HOLD_FLAG_PATH"])
    finally:
        restore.drop_database(pg_app, target)


def test_restore_from_drive_and_validation(pg_app, synced):
    target = f"wikijs_r{TODAY:%Y%m%d}"
    try:
        job = recover(pg_app, source="drive", drive_id=synced.id, databases=["wikijs"])
        assert job.status == "ok", job_log(job)
        assert target in dbs(pg_app)
    finally:
        restore.drop_database(pg_app, target)
    assert recover(pg_app, databases=["nope"]).status == "failed"
    assert recover(pg_app, databases=["bad;name"]).status == "failed"
    assert recover(pg_app, source="elsewhere").status == "failed"
    assert recover(pg_app, night="2001-01-01").status == "failed"


def test_set_hold_reason_is_one_line(app):
    restore.set_hold(app, True, "line one\nline two")
    text = pathlib.Path(app.config["HOLD_FLAG_PATH"]).read_text()
    assert text.count("\n") == 1 and text.startswith("line one line two [since ")
    restore.set_hold(app, False)


def test_target_name_and_quote_ident():
    long = "x" * 63
    assert restore.target_name(long, "_321verify") == "x" * 53 + "_321verify"
    assert restore.target_name("wikijs", f"_r{TODAY:%Y%m%d}") == f"wikijs_r{TODAY:%Y%m%d}"
    assert restore.quote_ident('we"ird') == '"we""ird"'


def test_hold_flag_never_clobbers_or_deletes_other_files(app, tmp_path):
    victim = tmp_path / "important.conf"
    victim.write_text("SECRET_KEY=abc\nOTHER=1\n")
    app.config["HOLD_FLAG_PATH"] = str(victim)
    with pytest.raises(restore.RestoreError):
        restore.set_hold(app, False)
    with pytest.raises(restore.RestoreError):
        restore.set_hold(app, True, "x")
    assert victim.read_text() == "SECRET_KEY=abc\nOTHER=1\n"
    st = restore.hold_status(app)
    assert "SECRET_KEY" not in st["reason"]

    app.config["HOLD_FLAG_PATH"] = os.path.join(app.config["SOURCE_ROOT"], "hold")
    with pytest.raises(restore.RestoreError, match="SOURCE_ROOT"):
        restore.set_hold(app, True, "x")
    dbfile = tmp_path / "321backup.db"
    old_uri = app.config["SQLALCHEMY_DATABASE_URI"]
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{dbfile}"
    app.config["HOLD_FLAG_PATH"] = str(dbfile)
    try:
        with pytest.raises(restore.RestoreError, match="own database"):
            restore.set_hold(app, False)
    finally:
        app.config["SQLALCHEMY_DATABASE_URI"] = old_uri
    app.config["HOLD_FLAG_PATH"] = "/nonexistent-dir/hold"
    with pytest.raises(restore.RestoreError, match="does not exist"):
        restore.set_hold(app, True, "x")

    hand = tmp_path / "hold-by-hand"
    hand.write_text("")                    # `touch`ed by an admin: a valid hold flag
    app.config["HOLD_FLAG_PATH"] = str(hand)
    assert restore.hold_status(app)["on"]
    restore.set_hold(app, False)
    assert not hand.exists()


def test_local_pg_host_must_be_local(app):
    from app.services import settings_service
    for ok in ("", "/var/run/postgresql", "localhost", "127.0.0.1", "::1"):
        assert settings_service.validate("LOCAL_PG_HOST", ok)[0], ok
    for bad in ("prod-db.example.org", "10.201.2.50", "localhost.evil.com"):
        assert not settings_service.validate("LOCAL_PG_HOST", bad)[0], bad
    app.config["LOCAL_PG_HOST"] = "prod-db.example.org"
    with pytest.raises(pgtools.PgToolError):
        pgtools.psql_conn_args(app)


def test_refresh_conflict_window(app, nights):
    from datetime import datetime, time
    day = TODAY
    at = lambda h, m: datetime.combine(day, time(h, m))  # noqa: E731
    assert restore.refresh_conflict(app, at(23, 0)) is None
    assert "02:00" in restore.refresh_conflict(app, at(1, 50))
    nights.add(day, status="running")
    assert "running" in restore.refresh_conflict(app, at(3, 0))
    assert restore.refresh_conflict(app, at(12, 0)) is None, "a run 'running' at noon is a crashed one"


def test_verify_skips_without_ssd(app, nights):
    from app.models import Event
    job = run_job(app, "verify_restore", "restore.run_verify_restore", params={})
    assert job.status == "skipped" and "no SSD" in job.summary
    assert Event.query.filter_by(code="VERIFY_NO_DRIVE").count() == 1


def test_verify_postponed_in_refresh_window(app, synced, monkeypatch):
    from datetime import datetime, time
    monkeypatch.setattr(restore, "_clock", lambda: datetime.combine(TODAY, time(1, 55)))
    job = run_job(app, "verify_restore", "restore.run_verify_restore", params={})
    assert job.status == "skipped" and "02:00" in job.summary
    rec = recover(app, mode="replace")
    assert rec.status == "failed" and "refresh" in rec.summary
