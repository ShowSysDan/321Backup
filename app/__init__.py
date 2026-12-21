"""321Backup — app factory."""
import logging

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event as sa_event, inspect, text
from sqlalchemy.engine import Engine

from config import config

db = SQLAlchemy()
logger = logging.getLogger(__name__)


@sa_event.listens_for(Engine, "connect")
def _sqlite_pragmas(dbapi_conn, _record):
    """WAL + FK enforcement for SQLite (the app's own state DB)."""
    try:
        import sqlite3
        if isinstance(dbapi_conn, sqlite3.Connection):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()
    except Exception:
        pass


def _add_missing_columns() -> None:
    """Tiny additive migration: create_all() makes new tables; this adds new
    nullable columns to existing tables so upgrades never need manual steps."""
    insp = inspect(db.engine)
    with db.engine.begin() as conn:
        for table in db.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl_type = col.type.compile(dialect=db.engine.dialect)
                default = ""
                if col.default is not None and getattr(col.default, "is_scalar", False):
                    v = col.default.arg
                    default = f" DEFAULT {int(v) if isinstance(v, bool) else repr(v)}"
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ddl_type}{default}'))
                logger.info("db: added column %s.%s", table.name, col.name)


def _add_missing_indexes() -> None:
    """create_all() only indexes the tables it creates: add indexes declared later to
    tables that already exist."""
    insp = inspect(db.engine)
    with db.engine.begin() as conn:
        for table in db.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {i["name"] for i in insp.get_indexes(table.name)}
            for index in table.indexes:
                if index.name and index.name not in have:
                    index.create(bind=conn, checkfirst=True)
                    logger.info("db: added index %s", index.name)


def create_app(config_name: str = "default") -> Flask:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = Flask(__name__)
    cfg = config[config_name]
    app.config.from_object(cfg)
    cfg.init_app(app)

    db.init_app(app)

    from app.__version__ import __version__
    app.config["APP_VERSION"] = __version__

    from app import models  # noqa: F401  (register tables)

    with app.app_context():
        db.create_all()
        _add_missing_columns()
        _add_missing_indexes()
        from app.services.settings_service import load_into_app
        load_into_app(app)
        from app.services.syslog_service import apply_syslog_config
        apply_syslog_config(app)

    @app.teardown_request
    def _rollback_on_error(exc):
        if exc is not None:
            db.session.rollback()

    @app.context_processor
    def _global_alerts():
        # Shown on every page (base.html): early removals, identity problems, a
        # stopped job runner... Never breaks a page.
        try:
            from app.services.alerts import current_alerts
            return {"global_alerts": current_alerts(app)}
        except Exception:
            logger.exception("alerts failed")
            db.session.rollback()
            return {"global_alerts": []}

    from app.routes.guard import init_guard
    init_guard(app)

    from app.routes.main import main_bp
    from app.routes.api import api_bp
    from app.routes.explore_api import explore_bp
    from app.routes.settings_api import settings_api_bp
    app.register_blueprint(main_bp)
    app.register_blueprint(api_bp, url_prefix="/api")
    app.register_blueprint(explore_bp, url_prefix="/api/explore")
    app.register_blueprint(settings_api_bp, url_prefix="/api")
    from app.routes.keys_api import keys_api_bp
    app.register_blueprint(keys_api_bp, url_prefix="/api")

    _register_job_handlers()

    from app.services import jobs
    jobs.set_app(app)
    from app.services import ntfy
    ntfy.set_app(app)
    if app.config.get("START_BACKGROUND"):
        jobs.init_runner(app)
        from app.services.scheduler import init_scheduler
        init_scheduler(app)
        from app.services import watchdog
        watchdog.start(app)
        # Read-only status readout over SSH (its own thread and event loop). A taken
        # port is logged and the app keeps running.
        from app.services import terminal
        terminal.start(app)
        from app.services.events import event
        with app.app_context():         # db.engine needs an app context, or the event reaches syslog only
            event("INFO", "APP_START", f"321Backup {__version__} started")

    return app


def _register_job_handlers() -> None:
    from app.services.jobs import register_handler
    from app.services import drive_keys, drive_manager, repair, restore, scrub, source, sync

    register_handler("sync.run_sync", sync.run_sync)
    register_handler("repair.run_repair", repair.run_repair)
    register_handler("repair.run_fsck", repair.run_fsck)
    register_handler("scrub.run_scrub", scrub.run_scrub)
    register_handler("restore.run_verify_restore", restore.run_verify_restore)
    register_handler("restore.run_restore", restore.run_restore)
    register_handler("drive_manager.run_initialize", drive_manager.run_initialize)
    register_handler("source.run_source_check", source.run_source_check)
    register_handler("drive_keys.run_key_sync", drive_keys.run_key_sync)
    register_handler("drive_keys.run_encrypt", drive_keys.run_encrypt)
    register_handler("drive_keys.run_rekey", drive_keys.run_rekey)
    register_handler("drive_keys.run_erase", drive_keys.run_erase)
