"""
Settings API (/api).

  GET  /api/settings              all settings (sensitive values masked as '***')
  PUT  /api/settings              {KEY: value, ...} bulk update
  POST /api/settings/syslog/test  send a test record to the configured syslog target
  POST /api/settings/kuma/test    push the current health to Uptime Kuma now
  POST /api/settings/ntfy/test    send a test notification to the ntfy topic

Settings live in the app's own SQLite database (app_settings) and apply
immediately. A PUT validates every key first-to-last, writes the valid ones
(update_setting(..., apply=False)) and then runs apply_side_effects() ONCE for
all changed keys, so saving a whole group reschedules / reconfigures syslog a
single time. Sensitive keys sent as '***' or '' are left unchanged; JSON null
clears them.

The syslog and Uptime Kuma destinations (MOVED_FROM_ENV) can be changed here since
0.6.0. Such a change is first logged as a WARNING event (ALERT_DESTINATION_CHANGED)
while the OLD destination is still in effect, so whoever watches it sees the move;
the Kuma token is never logged, only the host. The same goes for the ntfy topic URL
(the topic is its password on a public server): only its host is logged, and moving it
to another server clears the stored ntfy token unless a new one comes in the same save,
so a token is never sent to a server it was not entered for.

Locked settings (paths, programs, drive backend and filters, local PostgreSQL
connection, SSH readout listener) cannot be changed here: they come from
.env in the app folder (settings_service.LOCKED_KEYS). Trying is refused (400 for
that key) and logged as a WARNING event with the client address. Every accepted
change is logged with the client address too.
"""
import logging

from flask import Blueprint, current_app, jsonify, request

from app import db
from app.routes._helpers import err
from app.services.settings_service import (
    ALERT_DESTINATION_KEYS,
    ENV_FILE_HINT,
    LOCKED_KEYS,
    SCHEMA_MAP,
    all_settings_dicts,
    apply_side_effects,
    update_setting,
    validate,
)

logger = logging.getLogger(__name__)

settings_api_bp = Blueprint("settings_api", __name__)


def _describe(key: str, value) -> str:
    """A destination for the log: the Kuma / ntfy URL without its token or topic."""
    v = str(value or "").strip()
    if not v:
        return "(off)" if key in ("KUMA_PUSH_URL", "NTFY_URL") else "(empty)"
    if key in ("KUMA_PUSH_URL", "NTFY_URL"):
        from urllib.parse import urlsplit
        try:
            return f"{urlsplit(v).scheme}://{urlsplit(v).netloc}/…"
        except ValueError:
            return "(invalid URL)"
    return v


def _host(url) -> str:
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(str(url or "").strip())
        return f"{parts.scheme}://{parts.netloc}".lower() if parts.netloc else ""
    except ValueError:
        return ""


@settings_api_bp.route("/settings", methods=["GET"])
def get_settings():
    return jsonify(all_settings_dicts(mask_sensitive=True))


@settings_api_bp.route("/settings", methods=["PUT"])
def put_settings():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not body:
        return err("Expected a JSON object of {key: value} pairs")
    app = current_app._get_current_object()

    errors: dict[str, str] = {}
    cleaned: dict[str, str] = {}
    refused: list[str] = []
    client = request.remote_addr or "?"
    for key, raw in body.items():
        schema = SCHEMA_MAP.get(key)
        if schema is None:
            errors[str(key)] = f"Unknown setting {key!r}"
            continue
        if isinstance(raw, (dict, list)):
            errors[key] = f"{schema['label']}: invalid value"
            continue
        if schema.get("sensitive") and raw is not None and str(raw).strip() in ("", "***"):
            continue                # placeholder / untouched field: keep the stored secret
        if key in LOCKED_KEYS:
            current = app.config.get(key)
            shown = "" if current is None else (("true" if current else "false")
                                                if isinstance(current, bool) else str(current))
            if not schema.get("sensitive") and str(raw if raw is not None else "").strip() == shown:
                continue            # unchanged read-only field sent back by a form: ignore
            errors[key] = (f"{schema['label']} can only be changed in {ENV_FILE_HINT} "
                           "(then restart 321backup); it is read-only here")
            refused.append(key)
            continue
        if schema.get("sensitive") and raw is None:
            raw = ""                # explicit null clears a sensitive value
        ok, value, msg = validate(key, raw)
        if not ok:
            errors[key] = msg
            continue
        cleaned[key] = value

    if "NTFY_URL" in cleaned and "NTFY_TOKEN" not in cleaned and _host(cleaned["NTFY_URL"]) != _host(
            app.config.get("NTFY_URL")) and (app.config.get("NTFY_TOKEN") or ""):
        cleaned["NTFY_TOKEN"] = ""      # never send the old token to another server

    from app.services.events import event
    moves = []
    for key in ALERT_DESTINATION_KEYS:
        if key in cleaned and cleaned[key] != str(app.config.get(key) or ""):
            moves.append(f"{key} {_describe(key, app.config.get(key))} -> {_describe(key, cleaned[key])}")
    if moves:
        event("WARNING", "ALERT_DESTINATION_CHANGED",
              f"alert destination changed from {client}: {'; '.join(moves)}", client=client)

    changed: list[str] = []
    for key, value in cleaned.items():
        current = app.config.get(key)
        try:
            update_setting(app, key, value, apply=False)
        except ValueError as exc:
            errors[key] = str(exc)
            continue
        except Exception as exc:
            db.session.rollback()
            logger.exception("settings: saving %s failed", key)
            errors[key] = f"could not be saved: {exc}"
            continue
        if app.config.get(key) != current:
            changed.append(key)

    if refused:
        event("WARNING", "SETTINGS_REFUSED",
              f"refused a change to read-only setting(s) {', '.join(refused)} from {client}", client=client)
    if changed:
        apply_side_effects(app, changed)
        event("INFO", "SETTINGS_CHANGED", f"{', '.join(changed)} changed from {client}", client=client)

    payload = {"updated": changed, "saved": sorted(cleaned.keys() - errors.keys()),
               "errors": list(errors.values()), "error_keys": errors}
    if errors and not cleaned:
        payload["error"] = "; ".join(errors.values())
        return jsonify(payload), 400
    return jsonify(payload)


@settings_api_bp.route("/settings/syslog/test", methods=["POST"])
def syslog_test():
    from app.services.syslog_service import send_test_message
    try:
        return jsonify(send_test_message(current_app._get_current_object()))
    except Exception as exc:
        logger.exception("syslog test failed")
        return jsonify({"sent": False, "reason": f"{type(exc).__name__}: {exc}"})


@settings_api_bp.route("/settings/kuma/test", methods=["POST"])
def kuma_test():
    from app.services import kuma
    app = current_app._get_current_object()
    if not (app.config.get("KUMA_PUSH_URL") or "").strip():
        return jsonify({"ok": False, "message": "No Uptime Kuma push URL is configured."})
    try:
        return jsonify(kuma.test_push(app))
    except Exception as exc:
        logger.exception("kuma test failed")
        return jsonify({"ok": False, "message": f"{type(exc).__name__}: {exc}"})


@settings_api_bp.route("/settings/ntfy/test", methods=["POST"])
def ntfy_test():
    from app.services import ntfy
    app = current_app._get_current_object()
    if not ntfy.configured(app):
        return jsonify({"ok": False, "message": "No ntfy topic URL is configured."})
    try:
        return jsonify(ntfy.test_send(app))
    except Exception as exc:
        logger.exception("ntfy test failed")
        return jsonify({"ok": False, "message": f"{type(exc).__name__}: {exc}"})
