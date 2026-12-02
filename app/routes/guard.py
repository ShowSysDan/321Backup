"""
Request guard. 321Backup has no login (yet), so the only protection against a
web page in someone's browser silently POSTing to the API is to require
Content-Type: application/json on every state-changing /api request: a
cross-origin form can't send that without a CORS preflight, which we never
answer. Same rule as Leash.
"""
from flask import jsonify, request

_STATE_CHANGING = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def init_guard(app) -> None:
    @app.before_request
    def _json_only_for_writes():
        if request.method not in _STATE_CHANGING or not (request.path or "").startswith("/api/"):
            return None
        ctype = (request.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return jsonify({"error": "State-changing requests must use Content-Type: application/json"}), 415
        return None

    @app.after_request
    def _security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp
