"""Are the root-installed files the ones in this checkout?

An upgrade is `git pull` + `systemctl restart 321backup`: deploy/prestart.sh (as the
service user) installs requirements and the like, but files installed as ROOT are only
replaced by `sudo ./install.sh` (on purpose: the service user can write the checkout).
A newer app then calls verbs the old helper does not know (it answers with its usage
line), or runs under an old unit. This compares the installed copies with the checkout
so the dashboard says plainly when install.sh is needed:

  * the privileged helper   /usr/local/sbin/321backup-helper
  * the systemd unit        /etc/systemd/system/321backup.service (rendered from the template)
  * the 02:00 refresh script /usr/local/bin/refresh-test-db.sh (only when the installed
    one is the 321Backup version, i.e. has a HOLD= line; others are left alone by install.sh)

The sudoers rule is root-only readable and is not checked; CHANGELOG.md says when it changes.
"""
from __future__ import annotations

import grp
import os
import pwd
import threading
from pathlib import Path

from config import BASE_DIR

REPO_HELPER = BASE_DIR / "deploy" / "321backup-helper"
REPO_UNIT = BASE_DIR / "deploy" / "321backup.service"
REPO_REFRESH = BASE_DIR / "deploy" / "refresh-test-db.sh"
UNIT_PATH = "/etc/systemd/system/321backup.service"
REFRESH_PATH = "/usr/local/bin/refresh-test-db.sh"
DEFAULT_HOLD = "/var/lib/321backup/hold-refresh"
FIX = "run `cd ~/321Backup && sudo ./install.sh` (it shows each change and asks, then restarts the service)"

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


def _read(p: Path) -> bytes | None:
    try:
        return p.read_bytes()
    except OSError:
        return None


def _expected_unit() -> bytes | None:
    tpl = _read(REPO_UNIT)
    if tpl is None:
        return None
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
        group = grp.getgrgid(os.getgid()).gr_name
    except KeyError:
        return None
    return (tpl.replace(b"@APP_DIR@", str(BASE_DIR).encode())
               .replace(b"@RUN_USER@", user.encode())
               .replace(b"@RUN_GROUP@", group.encode()))


def _expected_refresh(hold: str) -> bytes | None:
    src = _read(REPO_REFRESH)
    if src is None:
        return None
    old = b"\nHOLD=" + DEFAULT_HOLD.encode() + b" "
    return src.replace(old, b"\nHOLD=" + hold.encode() + b" ", 1)


def stale_root_files(cfg) -> list[str]:
    """Installed root files that differ from this checkout (empty when all match, when
    not on the real dock, or when a file cannot be read)."""
    if (cfg.get("DRIVE_BACKEND") or "linux").strip().lower() != "linux":
        return []
    out: list[str] = []
    if helper_problem(cfg):
        from app.services.drives.linux import HELPER_PATH
        out.append(str(cfg.get("HELPER_PATH") or HELPER_PATH))
    unit = Path(cfg.get("UNIT_PATH") or UNIT_PATH)
    have, want = _read(unit), _expected_unit()
    if have is not None and want is not None and have != want:
        out.append(str(unit))
    refresh = Path(cfg.get("REFRESH_SCRIPT_PATH") or REFRESH_PATH)
    have = _read(refresh)
    if have is not None and b"\nHOLD=" in have:
        want = _expected_refresh(str(cfg.get("HOLD_FLAG_PATH") or DEFAULT_HOLD))
        if want is not None and have != want:
            out.append(str(refresh))
    return out


def install_problem(cfg) -> str | None:
    """One sentence for the dashboard banner, or None."""
    try:
        stale = stale_root_files(cfg)
    except Exception:
        return None
    if not stale:
        return None
    hp = helper_problem(cfg)
    if hp and len(stale) == 1:
        return hp
    return (f"Installed as root and older than this checkout: {', '.join(stale)} (usually: `git pull` "
            f"brought a version that changes them; a restart alone does not install root files): {FIX}.")


def helper_usage_hint(verb: str, message: str) -> str | None:
    """A clearer error when the installed helper does not know a verb."""
    if "usage:" in message and "321backup-helper" in message:
        return (f"the installed helper does not know '{verb}': it is older than this version of "
                f"321Backup; {FIX}")
    return None
