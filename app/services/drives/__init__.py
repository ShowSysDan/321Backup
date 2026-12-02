"""
Drive backends: get_backend(app) returns the DriveBackend selected by the
DRIVE_BACKEND setting ("linux" for the real dock, "sim" for directories).

The instance is cached and rebuilt automatically whenever any setting it was
built from changes; settings_service also calls reset_backend() after
DRIVE_BACKEND / SIM_DRIVE_ROOT edits.
"""
from __future__ import annotations

import threading

from .base import DeviceInfo, DriveBackend, DriveError, LABEL_PREFIX, fs_label_for  # noqa: F401

_lock = threading.Lock()
_cache: tuple | None = None   # (key, backend)


def _split(value) -> tuple[str, ...]:
    return tuple(p.strip() for p in str(value or "").split(",") if p.strip())


def get_backend(app=None) -> DriveBackend:
    global _cache
    if app is None:
        from flask import current_app
        app = current_app._get_current_object()
    cfg = app.config
    kind = (cfg.get("DRIVE_BACKEND") or "linux").strip().lower()
    if kind == "sim":
        key = ("sim", cfg.get("SIM_DRIVE_ROOT") or "/var/lib/321backup/simdrives",
               _split(cfg.get("DRIVE_EXCLUDE")))
    elif kind == "linux":
        key = ("linux", cfg.get("MOUNT_ROOT") or "/mnt/321backup", _split(cfg.get("DRIVE_TRANSPORTS") or "usb"),
               _split(cfg.get("DRIVE_EXCLUDE")), cfg.get("HELPER_PATH") or "")
    else:
        raise DriveError(f"unknown DRIVE_BACKEND {kind!r}")
    with _lock:
        if _cache is not None and _cache[0] == key:
            return _cache[1]
        if kind == "sim":
            from .sim import SimBackend
            backend: DriveBackend = SimBackend(key[1], exclude=key[2])
        else:
            from .linux import HELPER_PATH, LinuxBackend
            backend = LinuxBackend(mount_root=key[1], transports=key[2], exclude=key[3],
                                   helper=key[4] or HELPER_PATH)
        _cache = (key, backend)
        return backend


def reset_backend() -> None:
    """Forget the cached backend; the next get_backend() builds a fresh one."""
    global _cache
    with _lock:
        _cache = None
