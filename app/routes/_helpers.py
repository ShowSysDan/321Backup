"""Shared helpers for route blueprints."""
import re
from datetime import date

from flask import jsonify

NIGHT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DB_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,63}$")
DRIVE_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,12}$")


def err(msg: str, code: int = 400):
    return jsonify({"error": msg}), code


def parse_night(value) -> date | None:
    """'YYYY-MM-DD' → date, or None if invalid."""
    if not isinstance(value, str) or not NIGHT_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None
