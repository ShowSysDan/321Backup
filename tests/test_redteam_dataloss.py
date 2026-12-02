"""Regression tests for the final red-team data-loss findings (DL-1 … DL-8).

Each test reproduces the scenario the red team reported and checks the fixed
behaviour. They use the sim drive backend and the throwaway PostgreSQL 16 cluster."""
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
from datetime import timedelta

import pytest

import make_demo_data as demo
from app import db
from app.models import DriveNight, Event, Job, SourceNight, VerifyResult
from app.services import jobs, pgtools, restore, source
from app.services import sync as sync_mod
from conftest import TODAY, apply_settings, job_log, run_job


# ── helpers ──────────────────────────────────────────────────────────────

def recover(app, **params):
    base = {"source": "headset", "night": TODAY.isoformat(), "drive_id": None, "databases": None,
            "mode": "suffix", "include_globals": False, "hold": False}
    base.update(params)
    return run_job(app, "restore", "restore.run_restore", params=base)


def sync(app, drive, trigger="manual"):
    job = jobs.submit("sync", "sync.run_sync", drive_id=drive.id, params={"drive_id": drive.id},
                      trigger=trigger, dedupe=False)
    jobs.run_job_now(app, job.id)
    db.session.expire_all()
    return db.session.get(Job, job.id)


def run_queued(app):
    for j in Job.query.filter_by(status="queued").order_by(Job.id).all():
        jobs.run_job_now(app, j.id)
    db.session.expire_all()


def drive_nights_dir(app, key="blue-1"):
    return os.path.join(app.config["SIM_DRIVE_ROOT"], key, "fs", "321backup", "nights")


def drop_restored(app):
    for n in pgtools.list_databases(app):
        if "_r20" in n or n.endswith("_321verify") or n.endswith(restore.OLD_SUFFIX) or n.startswith("t321_"):
            restore.drop_database(app, n)


def count(app, dbname, sql):
    return int(pgtools.run_sql(app, dbname, sql)[0][0])


TICKETS = 'SELECT count(*) FROM theater321."Ticket Sales";'


@pytest.fixture
def cleanup_dbs(pg_app):
    yield pg_app
    drop_restored(pg_app)


def truncate(path, fraction=0.5):
    with open(path, "r+b") as f:
        f.truncate(int(os.path.getsize(path) * fraction))


# ── DL-1: a night re-dumped or truncated on headset after the copy ────────

def test_dl1_redumped_night_keeps_drive_copy_restorable(pg_app, pg, nights, initialized_drive, cleanup_dbs):
    old = TODAY - timedelta(days=1)
    path = nights.add(old)
    drive = initialized_drive("Blue-1")
    assert sync(pg_app, drive).status == "ok"
    sums_at_copy = source.get_sums(SourceNight.query.filter_by(night=old).one())

    # Someone re-runs refresh-test-db.sh by hand: same folder, new dumps (new archive timestamps).
    demo.dump_databases(pg, path)
    nights.runs.append((old, "done"))
    nights.write_log()
    source.scan(pg_app)
    db.session.commit()
    sn = SourceNight.query.filter_by(night=old).one()
    assert sn.valid and source.get_sums(sn) != sums_at_copy
    assert source.sums_known(sn, sums_at_copy) == "earlier", "the copy-time sums are kept in the history"
    assert Event.query.filter_by(code="NIGHT_CHANGED_ON_HEADSET").count() == 1

    job = recover(pg_app, source="drive", drive_id=drive.id, night=old.isoformat(), databases=["wikijs"])
    assert job.status == "ok", job_log(job)
    assert "copied and verified by this installation" in job_log(job)
    assert "has changed since" in job_log(job)
    # The sync neither replaces nor deletes the (good, older) drive copy.
    assert sync(pg_app, drive).status == "skipped"
    assert DriveNight.query.filter_by(drive_id=drive.id, night=old).one().status == "ok"

    # headset rotates the night away: the drive copy is now the only one and still restores.
    shutil.rmtree(path)
    source.scan(pg_app)
    db.session.commit()
    job = recover(pg_app, source="drive", drive_id=drive.id, night=old.isoformat(), databases=["wikijs"])
    assert job.status == "ok", job_log(job)


def test_dl1_truncated_headset_redump_does_not_lock_out_good_drive_copy(pg_app, nights, initialized_drive,
                                                                         cleanup_dbs):
    old = TODAY - timedelta(days=1)
    path = nights.add(old)
    drive = initialized_drive("Blue-1")
    assert sync(pg_app, drive).status == "ok"
    truncate(os.path.join(path, "ProductionDatabase.dump"))
    nights.runs.append((old, "failed"))
    nights.write_log()
    source.scan(pg_app)
    db.session.commit()
    assert not SourceNight.query.filter_by(night=old).one().valid
    job = recover(pg_app, source="drive", drive_id=drive.id, night=old.isoformat(),
                  databases=["ProductionDatabase"])
    assert job.status == "ok", job_log(job)
    assert count(pg_app, f"ProductionDatabase_r{old:%Y%m%d}", TICKETS) > 0
    # The weekly verify of that night uses the same trust rule.
    v = run_job(pg_app, "verify_restore", "restore.run_verify_restore",
                params={"night": old.isoformat(), "drive_id": drive.id})
    assert v.status in ("ok", "warning"), job_log(v)


def test_dl1_sums_history_survives_running_and_missing_states(app):
    row = SourceNight(night=TODAY, path="/x", valid=True, present=True,
                      detail=json.dumps({"sums": {"a.dump": "AA"}}))
    new = {"sums": {}, "problems": []}
    assert source._carry_history(row.detail_dict, new) is False   # a re-run in progress: no sums yet
    assert new["sums_history"][0]["sums"] == {"a.dump": "AA"}
    row.detail = json.dumps({**new, "sums": {"a.dump": "BB"}})
    assert source.sums_known(row, {"a.dump": "aa"}) == "earlier"
    assert source.sums_known(row, {"a.dump": "bb"}) == "current"
    assert source.sums_known(row, {"a.dump": "cc"}) is None


# ── DL-2: replace restore of an invalid night ─────────────────────────────

def test_dl2_invalid_headset_night_needs_typed_override(pg_app, nights, client, cleanup_dbs):
    path = nights.add(TODAY)
    truncate(os.path.join(path, "ProductionDatabase.dump"), 2 / 3)
    source.scan(pg_app)
    db.session.commit()
    assert not SourceNight.query.filter_by(night=TODAY).one().valid
    before = count(pg_app, "ProductionDatabase", TICKETS)
    body = {"source": "headset", "night": TODAY.isoformat(), "mode": "replace", "confirm": "REPLACE",
            "databases": ["ProductionDatabase"]}
    r = client.post("/api/restore", json=body)
    assert r.status_code == 409
    data = r.get_json()
    assert data["needs_confirm"] == "unchecked" and data["confirm_text"] == TODAY.isoformat()
    assert "INVALID" in data["error"]
    assert Job.query.filter_by(kind="restore").count() == 0

    # With the override, the job reads the dump end to end before touching anything.
    r = client.post("/api/restore", json={**body, "confirm_unchecked": TODAY.isoformat()})
    assert r.status_code == 202
    jid = r.get_json()["job"]["id"]
    jobs.run_job_now(pg_app, jid)
    db.session.expire_all()
    job = db.session.get(Job, jid)
    assert job.status == "failed"
    assert "cannot be read end to end" in job_log(job) and "was not touched" in job_log(job)
    assert count(pg_app, "ProductionDatabase", TICKETS) == before, "the live test database is untouched"


def test_dl2_unchecked_night_without_sums_is_checked_first(pg_app, nights, cleanup_dbs):
    nights.add(TODAY)                       # never scanned, no SHA256SUMS
    job = recover(pg_app, databases=["wikijs"])
    assert job.status == "ok", job_log(job)
    log = job_log(job)
    assert "has not been checked yet: checking it before restoring" in log
    assert "WITHOUT checksum verification" not in log


def test_dl2_replace_failure_puts_the_original_back(pg_app, nights, live_dbs, monkeypatch, cleanup_dbs):
    nights.add(TODAY)
    pgtools.exec_sql(pg_app, "wikijs", "CREATE TABLE t321_live_marker(x int);")
    real = restore.pg_restore

    def failing(app, ctx, dump, dbname, create=False):
        res = real(app, ctx, dump, dbname, create=create)
        return {**res, "rc": 1, "errors": max(1, res["errors"])}

    monkeypatch.setattr(restore, "pg_restore", failing)
    job = recover(pg_app, mode="replace", databases=["wikijs"])
    assert job.status == "failed"
    assert "the original wikijs was put back unchanged" in job_log(job)
    names = pgtools.list_databases(pg_app)
    assert "wikijs" in names and "wikijs" + restore.OLD_SUFFIX not in names
    assert pgtools.run_sql(pg_app, "wikijs", "SELECT to_regclass('t321_live_marker')::text;")[0][0] \
        == "t321_live_marker", "the live database came back, not the half restore"

    monkeypatch.setattr(restore, "pg_restore", real)
    job = recover(pg_app, mode="replace", databases=["wikijs"])
    assert job.status == "ok", job_log(job)
    assert pgtools.run_sql(pg_app, "wikijs", "SELECT to_regclass('t321_live_marker')::text;")[0][0] is None
    assert "wikijs" + restore.OLD_SUFFIX not in pgtools.list_databases(pg_app)


def test_dl2_leftover_old_database_blocks_replace(pg_app, nights, cleanup_dbs):
    nights.add(TODAY)
    restore.create_database(pg_app, "wikijs" + restore.OLD_SUFFIX)
    job = recover(pg_app, mode="replace", databases=["wikijs"])
    assert job.status == "failed"
    assert "interrupted replace restore" in job_log(job)
    assert "wikijs" + restore.OLD_SUFFIX in pgtools.list_databases(pg_app), "never dropped automatically"


# ── DL-3: a forged night on an offsite drive ─────────────────────────────

def _forge_night(app, src_night, fake_night):
    nd = drive_nights_dir(app)
    dst = os.path.join(nd, fake_night.isoformat())
    shutil.copytree(os.path.join(nd, src_night.isoformat()), dst)
    g = os.path.join(dst, "globals.sql")
    with open(g, "a") as f:
        f.write("\nCREATE ROLE evil321 SUPERUSER LOGIN;\n")
    m = json.loads(pathlib.Path(dst, "manifest.json").read_text())
    m["night"] = fake_night.isoformat()
    m["files"]["globals.sql"] = {"size": os.path.getsize(g),
                                 "sha256": hashlib.sha256(pathlib.Path(g).read_bytes()).hexdigest()}
    with open(os.path.join(dst, "manifest.json"), "w") as f:
        json.dump(m, f)
    with open(os.path.join(dst, "SHA256SUMS"), "w") as f:
        for k in sorted(m["files"]):
            f.write(f"{m['files'][k]['sha256']}  {k}\n")


def test_dl3_forged_adopted_night_stays_untrusted_after_scrub(pg_app, nights, initialized_drive, client,
                                                             cleanup_dbs):
    nights.add(TODAY)
    drive = initialized_drive("Blue-1")
    assert sync(pg_app, drive).status == "ok"
    fake = TODAY - timedelta(days=40)
    _forge_night(pg_app, TODAY, fake)
    sync(pg_app, drive)
    run_queued(pg_app)                       # the scrub the sync queued
    dn = DriveNight.query.filter_by(drive_id=drive.id, night=fake).one()
    assert dn.status == "ok" and dn.verified_at is not None
    assert dn.origin == "adopted", "a scrub never turns an adopted copy into a trusted one"
    assert DriveNight.query.filter_by(drive_id=drive.id, night=TODAY).one().origin == "copied"

    body = {"source": "drive", "drive_id": drive.id, "night": fake.isoformat(), "databases": ["wikijs"],
            "include_globals": True}
    r = client.post("/api/restore", json=body)
    assert r.status_code == 409 and r.get_json()["needs_confirm"] == "untrusted"
    assert r.get_json()["confirm_text"] == "Blue-1"

    job = recover(pg_app, source="drive", drive_id=drive.id, night=fake.isoformat(), databases=["wikijs"],
                  include_globals=True)
    assert job.status == "failed" and "adopted" in job.summary
    # Typed override: restored, but globals.sql of the copy is never applied.
    job = recover(pg_app, source="drive", drive_id=drive.id, night=fake.isoformat(), databases=["wikijs"],
                  include_globals=True, allow_untrusted=True)
    assert job.status == "failed" and "globals.sql of this copy is not applied" in job.summary
    job = recover(pg_app, source="drive", drive_id=drive.id, night=fake.isoformat(), databases=["wikijs"],
                  allow_untrusted=True)
    assert job.status in ("ok", "warning"), job_log(job)
    assert Event.query.filter_by(code="RESTORE_UNTRUSTED_COPY").count() >= 1
    assert pgtools.run_sql(pg_app, "postgres", "SELECT 1 FROM pg_roles WHERE rolname = 'evil321';") == []


def test_dl3_adopted_copy_matching_headset_is_trusted(pg_app, nights, initialized_drive, cleanup_dbs):
    nights.add(TODAY)
    drive = initialized_drive("Blue-1")
    assert sync(pg_app, drive).status == "ok"
    # Lose the record of the copy: the next sync adopts the folder from its manifest.
    DriveNight.query.delete()
    db.session.commit()
    sync(pg_app, drive)
    dn = DriveNight.query.filter_by(drive_id=drive.id, night=TODAY).one()
    assert dn.origin == "adopted"
    job = recover(pg_app, source="drive", drive_id=drive.id, databases=["wikijs"])
    assert job.status == "ok", job_log(job)
    assert "checksums match headset's catalog" in job_log(job)


# ── DL-4: schema-only dumps ──────────────────────────────────────────────

def test_dl4_schema_only_dump_is_invalid_at_source(pg_app, pg, nights):
    path = nights.add(TODAY)
    subprocess.run([pg.tool("pg_dump"), "-Fc", "-s", "-f", os.path.join(path, "wikijs.dump"), *pg.conn("wikijs")],
                   check=True)
    source.scan(pg_app)
    db.session.commit()
    sn = SourceNight.query.filter_by(night=TODAY).one()
    assert not sn.valid
    assert any("no table data" in p for p in sn.detail_dict["problems"])
    assert source.eligible_nights(pg_app) == []


def test_dl4_compare_fails_on_empty_table_even_without_table_data(pg_app, cleanup_dbs):
    for name in ("t321_ref", "t321_empty"):
        restore.create_database(pg_app, name)
        pgtools.exec_sql(pg_app, name, "CREATE TABLE public.items(x int);")
    pgtools.exec_sql(pg_app, "t321_ref", "INSERT INTO public.items VALUES (1), (2);")
    toc = {"entries": [{"type": "TABLE", "schema": "public", "name": "items", "owner": None}]}
    res = restore.compare(pg_app, "t321_empty", "t321_ref", toc)
    assert res["severity"] == "failed"
    assert any(m["issue"] == "no table data in dump" for m in res["mismatches"])
    assert any("schema-only" in i for i in res["issues"])


# ── DL-5: the hold ───────────────────────────────────────────────────────

def test_dl5_hold_not_left_set_by_a_restore_that_never_started(pg_app, nights):
    job = recover(pg_app, night="2020-01-01", hold=True)
    assert job.status == "failed"
    assert restore.hold_status(pg_app)["on"] is False


def test_dl5_hold_set_only_after_the_night_is_verified(pg_app, nights, initialized_drive):
    nights.add(TODAY)
    drive = initialized_drive("Blue-1")
    assert sync(pg_app, drive).status == "ok"
    DriveNight.query.update({"origin": None})       # a row this version cannot vouch for
    db.session.commit()
    path = os.path.join(drive_nights_dir(pg_app), TODAY.isoformat(), "notes-extra.txt")
    # Make the drive's sums differ from headset's too, so the copy is untrusted.
    nd = os.path.dirname(path)
    with open(os.path.join(nd, "globals.sql"), "a") as f:
        f.write("-- changed\n")
    demo.write_script_sums(nd)
    job = recover(pg_app, source="drive", drive_id=drive.id, hold=True)
    assert job.status == "failed"
    assert restore.hold_status(pg_app)["on"] is False


def test_dl5_existing_hold_is_never_released_by_a_failed_restore(pg_app, nights):
    restore.set_hold(pg_app, True, "held by hand")
    job = recover(pg_app, night="2020-01-01", hold=True)
    assert job.status == "failed"
    st = restore.hold_status(pg_app)
    assert st["on"] and st["reason"] == "held by hand"


def _hold_snippet() -> str:
    text = pathlib.Path(os.path.dirname(__file__), "..", "docs", "SCRIPT_PATCH.md").read_text()
    sec = text[text.index("## 1. Hold flag"):text.index("## 2. Checksums")]
    return sec[sec.index("```bash") + len("```bash"):sec.index("```", sec.index("```bash") + 7)]


@pytest.mark.parametrize("kind", ["file", "symlink", "absent"])
def test_dl5_ops12_script_patch_hold_snippet(tmp_path, kind):
    flag = tmp_path / "hold-refresh"
    secret = tmp_path / "secret"
    secret.write_text("TOP-SECRET-LINE\n")
    if kind == "file":
        flag.write_text("recovery of 2026-11-30\x1b[31m (job 4) [since 2026-12-01T10:00:00Z]\n")
    elif kind == "symlink":
        flag.symlink_to(secret)
    logf = tmp_path / "log"
    script = ("set -u\nlog() { echo \"$*\" >> \"$LOGF\"; }\n"
              + _hold_snippet().replace("/var/lib/321backup/hold-refresh", str(flag))
              + "\nlog 'dropping test databases'\n")
    cp = subprocess.run(["bash", "-c", script], env={"LOGF": str(logf), "PATH": os.environ["PATH"]},
                        capture_output=True, text=True)
    assert cp.returncode == 0, cp.stderr
    out = logf.read_text()
    if kind == "absent":
        assert "dropping test databases" in out and "HOLD" not in out
        return
    assert "dropping test databases" not in out, "a hold skips the refresh of the test databases"
    assert "=== refresh done" in out
    assert "TOP-SECRET" not in out, "never reads through a symbolic link"
    assert "\x1b" not in out
    if kind == "file":
        assert "recovery of 2026-11-30" in out


# ── DL-6: FULL_READ_VERIFY ───────────────────────────────────────────────

def test_dl6_full_read_cannot_be_turned_off_over_http_and_source_check_always_reads(pg_app, nights, client):
    r = client.put("/api/settings", json={"FULL_READ_VERIFY": False})
    assert r.status_code == 400
    assert pg_app.config["FULL_READ_VERIFY"] is True
    apply_settings(pg_app, {"FULL_READ_VERIFY": "false"})        # as if set in .env
    path = nights.add(TODAY)
    truncate(os.path.join(path, "ProductionDatabase.dump"), 2 / 3)
    source.scan(pg_app)
    db.session.commit()
    sn = SourceNight.query.filter_by(night=TODAY).one()
    assert not sn.valid and any("unreadable" in p for p in sn.detail_dict["problems"])
    from app.services import alerts
    assert any(a.short == "full-read verify is off" and not a.down for a in alerts.collect(pg_app))


# ── DL-7: replacing a bad copy ───────────────────────────────────────────

def _corrupt_copy(app, drive, night=TODAY):
    with open(os.path.join(drive_nights_dir(app), night.isoformat(), "globals.sql"), "ab") as fh:
        fh.write(b"-- bitrot\n")
    j = run_job(app, "scrub", "scrub.run_scrub", drive_id=drive.id,
                params={"drive_id": drive.id, "nights": None, "due_only": False})
    assert j.status == "failed"
    assert DriveNight.query.filter_by(drive_id=drive.id, night=night).one().status == "corrupt"


def test_dl7_rename_error_keeps_the_old_copy(pg_app, nights, initialized_drive, monkeypatch):
    nights.add(TODAY)
    drive = initialized_drive("Blue-1")
    assert sync(pg_app, drive).status == "ok"
    _corrupt_copy(pg_app, drive)
    real = os.rename

    def flaky(src, dst, *a, **k):
        if str(src).endswith(".partial") and os.path.basename(str(dst)) == TODAY.isoformat():
            raise OSError(5, "Input/output error")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", flaky)
    assert sync(pg_app, drive).status == "failed"
    monkeypatch.setattr(os, "rename", real)
    assert sorted(os.listdir(drive_nights_dir(pg_app))) == [TODAY.isoformat()], "the old copy is back"
    assert sync(pg_app, drive).status == "warning"      # "replaced the bad copy"
    assert DriveNight.query.filter_by(drive_id=drive.id, night=TODAY).one().status == "ok"


def test_dl7_crash_between_the_renames_is_recovered(pg_app, nights, initialized_drive):
    nights.add(TODAY)
    drive = initialized_drive("Blue-1")
    assert sync(pg_app, drive).status == "ok"
    nd = drive_nights_dir(pg_app)
    final = os.path.join(nd, TODAY.isoformat())
    # State after "old copy moved aside, verified copy not yet renamed": the verified copy
    # (with its manifest) is still <night>.partial, the old one is <night>.replaced.
    os.rename(final, final + sync_mod.PARTIAL_SUFFIX)
    shutil.copytree(final + sync_mod.PARTIAL_SUFFIX, final + sync_mod.REPLACED_SUFFIX)
    drive_manager_mark(pg_app, drive, TODAY)
    j = run_job(pg_app, "repair", "repair.run_repair", drive_id=drive.id, params={"drive_id": drive.id})
    assert j.status in ("ok", "warning"), job_log(j)
    assert sorted(os.listdir(nd)) == [TODAY.isoformat()]
    assert Event.query.filter_by(code="NIGHT_RECOVERED").count() == 1
    assert DriveNight.query.filter_by(drive_id=drive.id, night=TODAY).one().status == "ok"


def test_dl7_replaced_folder_without_replacement_is_moved_back(pg_app, nights, initialized_drive):
    nights.add(TODAY)
    drive = initialized_drive("Blue-1")
    assert sync(pg_app, drive).status == "ok"
    nd = drive_nights_dir(pg_app)
    final = os.path.join(nd, TODAY.isoformat())
    os.rename(final, final + sync_mod.REPLACED_SUFFIX)
    assert sync(pg_app, drive).status in ("ok", "skipped")
    assert sorted(os.listdir(nd)) == [TODAY.isoformat()]


def drive_manager_mark(app, drive, night):
    from app.services import drive_manager
    drive_manager.mark_nights_touched(drive.id, [night], True)


# ── DL-8: suffix restore over an earlier recovery ────────────────────────

def test_dl8_second_suffix_restore_keeps_the_first(pg_app, nights, cleanup_dbs):
    nights.add(TODAY)
    assert recover(pg_app, databases=["wikijs"]).status == "ok"
    first = f"wikijs_r{TODAY:%Y%m%d}"
    pgtools.exec_sql(pg_app, first, "CREATE TABLE recovered_work(x int); INSERT INTO recovered_work VALUES (1);")
    job = recover(pg_app, databases=["wikijs"])
    assert job.status == "ok", job_log(job)
    assert f"wikijs_r{TODAY:%Y%m%d}_2" in pgtools.list_databases(pg_app)
    assert "it is kept" in job_log(job) and "dropping" not in job_log(job)
    assert pgtools.run_sql(pg_app, first, "SELECT count(*) FROM recovered_work;")[0][0] == "1"


def test_dl8_restore_database_refuses_to_drop_an_existing_recovery(pg_app, nights, cleanup_dbs):
    path = nights.add(TODAY)
    restore.create_database(pg_app, f"wikijs_r{TODAY:%Y%m%d}")

    class Ctx:
        def log(self, *a, **k): pass
        info = warn = error = log
        def check_cancel(self): pass

    with pytest.raises(restore.RestoreError, match="already exists"):
        restore.restore_database(pg_app, Ctx(), path, "wikijs", f"wikijs_r{TODAY:%Y%m%d}", {"applied": False})
