"""Is the root-installed helper the one in this checkout?

After `git pull`, restarting the service runs the new app code, but the privileged helper
in /usr/local/sbin is only replaced by `sudo ./install.sh`. A newer app then calls verbs
the old helper does not know (it answers with its usage line). This compares the two files
so the dashboard says so plainly instead of showing a cryptic helper error.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

from config import BASE_DIR

REPO_HELPER = BASE_DIR / "deploy" / "321backup-helper"
FIX = "run `cd ~/321Backup && sudo ./install.sh` (then the service restarts with the new helper)"

_lock = threading.Lock()
_cache: dict = {"key": None, "result": None}


def _stat_key(p: Path):
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def helper_problem(cfg) -> str | None:
    """None when fine (or not the real dock); otherwise a sentence for the banner."""
    if (cfg.get("DRIVE_BACKEND") or "linux").strip().lower() != "linux":
        return None
    from app.services.drives.linux import HELPER_PATH
    installed = Path(cfg.get("HELPER_PATH") or HELPER_PATH)
    key = (str(installed), _stat_key(installed), _stat_key(REPO_HELPER))
    with _lock:
        if _cache["key"] == key:
            return _cache["result"]
    result = _compare(installed)
    with _lock:
        _cache["key"], _cache["result"] = key, result
    return result


def _compare(installed: Path) -> str | None:
    try:
        repo = REPO_HELPER.read_bytes()
    except OSError:
        return None                       # no checkout copy to compare with (unusual layout)
    if not installed.exists():
        return f"The privileged helper {installed} is not installed: {FIX}."
    if not os.access(installed, os.R_OK):
        return None                       # cannot tell; the helper's own errors will say more
    try:
        if installed.read_bytes() == repo:
            return None
    except OSError:
        return None
    return (f"The installed helper {installed} is not the one in this checkout (usually: `git pull` "
            f"was done but install.sh was not run). Drive features added since then, such as SMART "
            f"reads, fail until it is updated: {FIX}.")


def helper_usage_hint(verb: str, message: str) -> str | None:
    """A clearer error when the installed helper does not know a verb."""
    if "usage:" in message and "321backup-helper" in message:
        return (f"the installed helper does not know '{verb}': it is older than this version of "
                f"321Backup; {FIX}")
    return None
