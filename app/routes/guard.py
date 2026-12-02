"""
Request guard. 321Backup has no login (yet), so this is the only thing between
a web page in someone's browser and the API that restores, erases drives and
changes settings:

  1. Host allowlist (every request). DNS rebinding makes a hostile page
     same-origin with the app; its requests then carry the attacker's host
     name in ``Host``. Only names in TRUSTED_HOSTS are served (400 otherwise).
     TRUSTED_HOSTS (env, comma-separated; ``*`` disables the check) defaults to
     localhost, 127.0.0.1, ::1, this machine's host name / FQDN and its own IP
     addresses.
  2. JSON-only writes. Every POST/PUT/PATCH/DELETE under /api must send
     ``Content-Type: application/json``: a cross-origin form cannot send that
     without a CORS preflight, which we never answer. Same rule as Leash.
  3. Origin check on writes. If the browser sends ``Origin`` (or, without it,
     ``Referer``), its host must be trusted too.
  4. No cross-site reads of /api. Browsers mark requests started by another
     site with ``Sec-Fetch-Site: cross-site``; such a request to /api (for
     example an <img> pointing at a CSV export, which mounts a drive) is
     refused with 403.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import socket
from urllib.parse import urlsplit

from flask import jsonify, request

logger = logging.getLogger(__name__)

_STATE_CHANGING = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _local_addresses() -> set[str]:
    """Host names and IP addresses this machine answers to (best effort, stdlib only)."""
    names = {"localhost", "127.0.0.1", "::1"}
    try:
        host = socket.gethostname()
        names.add(host.lower())
        names.add(socket.getfqdn().lower())
        for info in socket.getaddrinfo(host, None):
            names.add(info[4][0].lower())
    except OSError:
        pass
    # The address of the interface that would route to the LAN (no packet is sent).
    for probe, family in (("10.255.255.255", socket.AF_INET), ("fd00::1", socket.AF_INET6)):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.connect((probe, 9))
                names.add(s.getsockname()[0].lower())
        except OSError:
            pass
    return {n for n in names if n}


def trusted_hosts(app) -> set[str] | None:
    """The allowlist (lower-case host names / IPs), or None when the check is disabled."""
    raw = app.config.get("TRUSTED_HOSTS")
    if raw is None:
        raw = os.environ.get("TRUSTED_HOSTS", "")
    if isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        items = str(raw).split(",")
    items = [i.strip().lower() for i in items if i.strip()]
    if "*" in items:
        return None
    return set(items) | _local_addresses()


def _host_only(value: str) -> str:
    """'name:port' / '[v6]:port' / 'v4' → bare lower-case host."""
    value = (value or "").strip().lower()
    if value.startswith("["):
        return value[1:value.find("]")] if "]" in value else value
    if value.count(":") == 1:
        return value.split(":", 1)[0]
    if value.count(":") > 1:            # bare IPv6 without brackets
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            return value
    return value


def _url_host(url: str) -> str | None:
    try:
        return (urlsplit(url).hostname or "").lower() or None
    except ValueError:
        return None


def init_guard(app) -> None:
    allowed = trusted_hosts(app)
    if allowed is None:
        logger.warning("guard: TRUSTED_HOSTS=* — Host header check disabled")
    else:
        logger.info("guard: trusted hosts %s", ", ".join(sorted(allowed)))

    @app.before_request
    def _guard():
        path = request.path or ""
        if allowed is not None and _host_only(request.host) not in allowed:
            return jsonify({"error": "Untrusted Host header; add this name to TRUSTED_HOSTS in .env"}), 400
        if not path.startswith("/api/"):
            return None
        if (request.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            return jsonify({"error": "Cross-site requests to the API are not allowed"}), 403
        if request.method not in _STATE_CHANGING:
            return None
        ctype = (request.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return jsonify({"error": "State-changing requests must use Content-Type: application/json"}), 415
        origin = request.headers.get("Origin")
        source = origin if origin and origin != "null" else request.headers.get("Referer")
        if origin == "null" or source:
            host = _url_host(source) if source and source != "null" else None
            if host is None or (allowed is not None and host not in allowed) \
                    or (allowed is None and host != _host_only(request.host)):
                return jsonify({"error": "Request origin is not trusted"}), 403
        return None

    @app.after_request
    def _security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp
