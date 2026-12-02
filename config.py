"""
Minimal startup configuration.

SECRET_KEY, DATABASE_URL and a few process-level switches live here.
Operational settings are stored in the SQLite app_settings table and edited at
/settings; paths, programs, drive filters and alert destinations are read from
the environment only — see app/services/settings_service.py.

The app's own database is deliberately SQLite and deliberately NOT the
PostgreSQL cluster that 321Backup backs up and restores into: the local test
cluster is dropped and rebuilt every night, and the app has to keep working
(and keep showing what is on the SSDs) when PostgreSQL is broken.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "change-me-in-production")
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"timeout": 30, "check_same_thread": False}}
    # Start the scheduler / job runner / drive poller. Tests turn this off.
    START_BACKGROUND = True
    # First-boot seed overrides (env → DB on first start only), e.g. DRIVE_BACKEND=sim
    SEED_FROM_ENV = True
    # Host names / IPs the app answers to (comma-separated; "*" = no check). There is no
    # login, so this is what stops DNS-rebinding pages from driving the API. None = only
    # localhost and this machine's own names/addresses (app/routes/guard.py).
    TRUSTED_HOSTS = os.environ.get("TRUSTED_HOSTS") or None
    # No request body the app accepts is anywhere near this big (DOS-1).
    MAX_CONTENT_LENGTH = 64 * 1024
    PRODUCTION = False
    # The simulated drive backend is refused in production unless this is set.
    ALLOW_SIM_BACKEND = _truthy(os.environ.get("ALLOW_SIM_BACKEND"))
    # Root-owned dock pin, read by the privileged helper and (read-only) by the app.
    HELPER_CONF = os.environ.get("HELPER_CONF", "/etc/321backup/helper.conf")
    # Root-owned id of this installation, written into every drive marker (install.sh).
    INSTALL_ID_FILE = os.environ.get("INSTALL_ID_FILE", "/etc/321backup/install-id")
    # Host key of the SSH status readout (app/services/terminal.py): created once, 0600.
    TERMINAL_HOST_KEY = os.environ.get("TERMINAL_HOST_KEY") or str(BASE_DIR / "data" / "ssh_host_key")

    @classmethod
    def init_app(cls, app):
        uri = app.config.get("SQLALCHEMY_DATABASE_URI") or ""
        if uri.startswith("sqlite:///"):
            db_path = Path(uri.replace("sqlite:///", "", 1))
            if str(db_path) != ":memory:":
                db_path.parent.mkdir(parents=True, exist_ok=True)


class DevelopmentConfig(Config):
    # The Werkzeug debugger runs code typed into an error page: only on request.
    DEBUG = _truthy(os.environ.get("FLASK_DEBUG"))
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL", f"sqlite:///{BASE_DIR / 'devdata' / '321backup_dev.db'}"
    )


class ProductionConfig(Config):
    DEBUG = False
    PRODUCTION = True
    # Inside the app folder (the repo checkout in the run user's home, e.g.
    # /home/<user>/321Backup/data/321backup.db). install.sh creates data/ for the run user.
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL", f"sqlite:///{BASE_DIR / 'data' / '321backup.db'}"
    )

    @classmethod
    def init_app(cls, app):
        if app.config.get("SECRET_KEY") in (None, "", "change-me-in-production"):
            raise RuntimeError("SECRET_KEY must be set to a random value in production (.env).")
        super().init_app(app)


class TestConfig(Config):
    TESTING = True
    START_BACKGROUND = False
    SEED_FROM_ENV = False
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_ENGINE_OPTIONS = {
        "connect_args": {"check_same_thread": False},
        "poolclass": __import__("sqlalchemy.pool", fromlist=["StaticPool"]).StaticPool,
    }


config = {
    "development": DevelopmentConfig,
    "production": ProductionConfig,
    "testing": TestConfig,
    "default": DevelopmentConfig,
}
