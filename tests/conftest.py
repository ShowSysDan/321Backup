"""
Shared pytest fixtures.

* ``app``        — create_app("testing") (in-memory SQLite, no background threads) with every
                   path setting pointed into the test's tmp dir and DRIVE_BACKEND=sim.
* ``pg``         — one real PostgreSQL 16 cluster per test session (tmp dir, unix socket,
                   free port, started as the unprivileged ``pgtest`` user when running as
                   root) holding the live test copies ProductionDatabase and wikijs.
* ``dump_template`` — globals.sql + <db>.dump of those databases, made once per session.
* ``nights``     — builds SOURCE_ROOT/<date> folders + a matching pg-refresh.log for a test.
* ``sim_drive``  — creates a simulated dock device (blank or initialized).
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from datetime import date, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import make_demo_data as demo  # noqa: E402

PG_BIN = os.environ.get("TEST_PG_BIN", "/usr/lib/postgresql/16/bin")
TODAY = date.today()


def _reset_module_state() -> None:
    from app.services import drive_manager, jobs
    from app.services.drives import reset_backend

    reset_backend()
    with drive_manager._lock:
        drive_manager._mounted.clear()
        drive_manager._claimed.clear()
        drive_manager._crypt_busy.clear()
        drive_manager._released_dead.clear()
        drive_manager._probe_cache.clear()
        drive_manager._devices = []
        drive_manager._ambiguous_fs.clear()
        drive_manager._reported.clear()
    drive_manager._startup_scan = False
    drive_manager._install_id = None
    jobs._runner_error = None
    from app.services import watchdog
    watchdog._stuck_reported.clear()
    while not jobs._queue.empty():
        try:
            jobs._queue.get_nowait()
            jobs._queue.task_done()
        except Exception:
            break
    jobs._cancel_flags.clear()
    jobs._current_job_id = None
    from app.services import identify
    identify.shutdown()
    identify._last_error = None
    identify._last_start = identify._last_event = -1e9
    from app.services import health
    health.reset_state()
    from app.services import drive_keys
    drive_keys._pending.clear()
    from app.services import ntfy
    ntfy.reset_state()
    drive_keys.forget_cache()


# ── PostgreSQL ───────────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def pg():
    if not os.path.exists(os.path.join(PG_BIN, "pg_ctl")):
        pytest.fail(f"PostgreSQL binaries not found in {PG_BIN} (set TEST_PG_BIN)")
    # pytest's own tmp dirs are 0700 root-owned; the server user must be able to reach its dirs.
    base = tempfile.mkdtemp(prefix="321b-pgtest-")
    os.chmod(base, 0o755)
    cluster = demo.PgCluster(PG_BIN, base, demo.free_port())
    cluster.init()
    cluster.start()
    try:
        demo.create_demo_databases(cluster)
        yield cluster
    finally:
        cluster.stop()
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(scope="session")
def dump_template(pg, tmp_path_factory):
    d = str(tmp_path_factory.mktemp("dump-template"))
    demo.dump_databases(pg, d)
    return d


@pytest.fixture
def live_dbs(pg):
    """Use when a test changes the live test copies: rebuilds them afterwards."""
    yield pg
    demo.create_demo_databases(pg)


# ── App ──────────────────────────────────────────────────────────────────

@pytest.fixture
def paths(tmp_path):
    p = {
        "SOURCE_ROOT": str(tmp_path / "pgbackups"),
        "REFRESH_LOG": str(tmp_path / "log" / "pg-refresh.log"),
        "SIM_DRIVE_ROOT": str(tmp_path / "simdrives"),
        "MOUNT_ROOT": str(tmp_path / "mnt"),
        "HOLD_FLAG_PATH": str(tmp_path / "state" / "hold-refresh"),
    }
    for k in ("SOURCE_ROOT", "SIM_DRIVE_ROOT"):
        os.makedirs(p[k], exist_ok=True)
    os.makedirs(os.path.dirname(p["REFRESH_LOG"]), exist_ok=True)
    os.makedirs(os.path.dirname(p["HOLD_FLAG_PATH"]), exist_ok=True)
    return p


def apply_settings(app, values: dict) -> None:
    from app.services.settings_service import update_setting
    with app.app_context():
        for k, v in values.items():
            update_setting(app, k, v, apply=False)


@pytest.fixture(autouse=True)
def _midday_clock(monkeypatch):
    """Restores refuse to overlap the 02:00 refresh (restore.refresh_conflict); pin the
    clock it reads to midday so the suite does not depend on when it runs."""
    from datetime import datetime, time
    from app.services import restore, watchdog
    monkeypatch.setattr(restore, "_clock", lambda: datetime.combine(date.today(), time(12, 0)))
    monkeypatch.setattr(watchdog, "_now", lambda: datetime.combine(date.today(), time(12, 0)))


@pytest.fixture
def app(paths):
    from app import create_app, db

    _reset_module_state()
    application = create_app("testing")
    apply_settings(application, {
        **paths,
        "DRIVE_BACKEND": "sim",
        "PG_BIN_DIR": PG_BIN,
        "SYSLOG_ENABLED": "false",
        "INSERT_SETTLE_SECONDS": "0",
        "KUMA_PUSH_URL": "",
        # Unreachable unless the pg fixture is used (pg_app): a port nothing listens on.
        "LOCAL_PG_HOST": paths["SOURCE_ROOT"] + "-nosock",
        "LOCAL_PG_PORT": "1",
    })
    from app.services.syslog_service import apply_syslog_config
    apply_syslog_config(application)
    ctx = application.app_context()
    ctx.push()
    try:
        yield application
    finally:
        db.session.remove()
        ctx.pop()
        with application.app_context():
            db.drop_all()
            db.engine.dispose()
        _reset_module_state()


@pytest.fixture
def pg_app(app, pg):
    apply_settings(app, pg.settings())
    return app


@pytest.fixture
def client(app):
    return app.test_client()


# ── Source nights ────────────────────────────────────────────────────────

class NightBuilder:
    """Creates night folders from the session dump template and writes the refresh log."""

    def __init__(self, app, template: str):
        self.app = app
        self.template = template
        self.runs: list[tuple[date, str]] = []

    @property
    def root(self) -> str:
        return self.app.config["SOURCE_ROOT"]

    def add(self, night: date, status: str = "done", *, script_sums: bool = False,
            pad_bytes: int = 0, folder: bool = True) -> str:
        path = os.path.join(self.root, night.isoformat())
        if folder:
            path = demo.make_night(self.template, self.root, night, script_sums=script_sums,
                                   pad_bytes=pad_bytes)
        self.runs.append((night, status))
        self.write_log()
        return path

    def write_log(self) -> None:
        demo.write_refresh_log(self.app.config["REFRESH_LOG"], self.runs, self.root)

    def days(self, n: int, end: date = TODAY, **kw) -> list[date]:
        out = [end - timedelta(days=i) for i in range(n - 1, -1, -1)]
        for d in out:
            self.add(d, **kw)
        return out


@pytest.fixture
def nights(app, dump_template):
    return NightBuilder(app, dump_template)


# ── Simulated drives / jobs ──────────────────────────────────────────────

@pytest.fixture
def sim_drive(app):
    """sim_drive(name, size_bytes=..., model=..., bay=...) → device dir (blank)."""
    def make(name: str, size_bytes: int = 256 * 1024 ** 2, **extra) -> str:
        d = os.path.join(app.config["SIM_DRIVE_ROOT"], name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "size_bytes"), "w") as fh:
            fh.write(str(size_bytes))
        for k, v in extra.items():
            with open(os.path.join(d, k), "w") as fh:
                fh.write(str(v))
        return d
    return make


def run_job(app, kind: str, handler: str, *, drive_id=None, params=None, dedupe=False):
    """Submit a job and run it synchronously. Returns the refreshed Job row."""
    from app import db
    from app.models import Job
    from app.services import jobs

    job = jobs.submit(kind, handler, drive_id=drive_id, params=params or {}, dedupe=dedupe)
    jobs.run_job_now(app, job.id)
    db.session.expire_all()
    return db.session.get(Job, job.id)


def job_log(job) -> str:
    from app.models import JobLog
    return "\n".join(f"{r.level} {r.message}" for r in
                     JobLog.query.filter_by(job_id=job.id).order_by(JobLog.id).all())


@pytest.fixture
def initialized_drive(app, sim_drive):
    """initialized_drive(name, size_bytes) → Drive row of a freshly initialized sim drive."""
    from app.models import Drive

    def make(name: str = "Blue-1", size_bytes: int = 256 * 1024 ** 2, key: str | None = None):
        key = key or name.lower()
        sim_drive(key, size_bytes)
        job = run_job(app, "initialize", "drive_manager.run_initialize",
                      params={"device_key": key, "name": name, "notes": "", "force": False})
        assert job.status == "ok", job_log(job)
        return Drive.query.filter_by(name=name).one()
    return make
