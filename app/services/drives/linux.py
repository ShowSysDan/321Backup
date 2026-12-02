"""
Real-hardware drive backend: SSDs in the Blackmagic dock on headset.

Enumeration needs no privileges:

    lsblk -J -b -o NAME,PATH,SERIAL,MODEL,SIZE,TRAN,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINT,HOTPLUG

A disk is a candidate only if its transport is one of DRIVE_TRANSPORTS (the
dock shows up as "usb"), it is not listed in DRIVE_EXCLUDE, and nothing on it
is mounted outside MOUNT_ROOT (so a system disk can never be offered, even if
it happens to be USB-attached).

Everything that needs root (mount, umount, mkfs) goes through the privileged
helper, the only command the service user may run with sudo:

    sudo -n /usr/local/sbin/321backup-helper mount  <fsdev> <MOUNT_ROOT>/<fs_uuid>
    sudo -n /usr/local/sbin/321backup-helper umount <MOUNT_ROOT>/<fs_uuid>
    sudo -n /usr/local/sbin/321backup-helper init   <diskdev> <name> <owner> <serial|-> <size_bytes>

The helper re-validates every argument itself (deploy/321backup-helper); the
checks here only exist to produce clear errors early. argv is always a list.
"""
from __future__ import annotations

import json
import logging
import os
import pwd
import re
import subprocess

from .base import DeviceInfo, DriveBackend, DriveError, fs_label_for

logger = logging.getLogger(__name__)

HELPER_PATH = "/usr/local/sbin/321backup-helper"
BY_PATH_DIR = "/dev/disk/by-path"
LSBLK_COLUMNS = "NAME,PATH,SERIAL,MODEL,SIZE,TRAN,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINT,HOTPLUG"

_DEV_RE = re.compile(r"^/dev/(sd[a-z]+[0-9]*|nvme[0-9]+n[0-9]+(p[0-9]+)?)$")
_DISK_RE = re.compile(r"^/dev/(sd[a-z]+|nvme[0-9]+n[0-9]+)$")
_SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]")
_SERIAL_ARG_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")   # must match the helper's check
_USB_PORT_RE = re.compile(r"-usb-(?:\d+:)?([0-9.]+)")
_LUN_RE = re.compile(r"-scsi-\d+:\d+:\d+:(\d+)$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,12}$")


def _csv(value) -> list[str]:
    return [p.strip() for p in str(value or "").split(",") if p.strip()]


def _unescape_mount_field(s: str) -> str:
    """/proc/mounts escapes space, tab, newline and backslash as \\ooo octal."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def _is_under(path: str, root: str) -> bool:
    root = os.path.normpath(root)
    path = os.path.normpath(path)
    return path == root or path.startswith(root + os.sep)


class LinuxBackend(DriveBackend):
    name = "linux"

    def __init__(self, mount_root: str = "/mnt/321backup", transports=("usb",), exclude=(),
                 helper: str = HELPER_PATH, owner: str | None = None):
        self.mount_root = os.path.normpath(mount_root or "/mnt/321backup")
        self.transports = {t.lower() for t in (_csv(transports) if isinstance(transports, str) else transports)}
        self.exclude = set(_csv(exclude) if isinstance(exclude, str) else exclude)
        self.helper = helper
        self.owner = owner or pwd.getpwuid(os.geteuid()).pw_name

    # ── helper / commands ─────────────────────────────────────────────────

    def _run(self, argv: list[str], timeout: int) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        except FileNotFoundError as exc:
            raise DriveError(f"{argv[0]} not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise DriveError(f"{' '.join(argv[:4])} timed out after {timeout}s") from exc

    def _helper(self, *args: str, timeout: int = 120) -> str:
        argv = ["sudo", "-n", self.helper, *args]
        res = self._run(argv, timeout)
        if res.returncode != 0:
            msg = (res.stderr or res.stdout or "").strip().splitlines()
            raise DriveError(f"helper {args[0]} failed (exit {res.returncode}): "
                             f"{msg[-1] if msg else 'no output'}")
        return res.stdout

    # ── enumeration ───────────────────────────────────────────────────────

    def _lsblk(self) -> list[dict]:
        res = self._run(["lsblk", "-J", "-b", "-o", LSBLK_COLUMNS], timeout=20)
        if res.returncode != 0:
            raise DriveError(f"lsblk failed: {res.stderr.strip()}")
        try:
            data = json.loads(res.stdout or "{}")
        except ValueError as exc:
            raise DriveError(f"lsblk returned invalid JSON: {exc}") from exc
        return data.get("blockdevices") or []

    @staticmethod
    def _descendants(node: dict):
        for child in node.get("children") or []:
            yield child
            yield from LinuxBackend._descendants(child)

    def _excluded(self, node: dict) -> bool:
        if not self.exclude:
            return False
        ids = {node.get("serial") or "", node.get("path") or "", node.get("name") or ""}
        ids.discard("")
        return bool(ids & self.exclude)

    def _mounted_outside(self, node: dict) -> bool:
        for n in [node, *self._descendants(node)]:
            mp = n.get("mountpoint")
            if mp and (mp.startswith("[") or not _is_under(mp, self.mount_root)):
                return True
        return False

    @staticmethod
    def _bay_map() -> dict[str, str]:
        """Disk name (sdb) → short bay description from its /dev/disk/by-path link."""
        out: dict[str, str] = {}
        try:
            names = os.listdir(BY_PATH_DIR)
        except OSError:
            return out
        for link in sorted(names):
            if "-part" in link:
                continue
            m = _USB_PORT_RE.search(link)
            if not m:
                continue
            target = os.path.basename(os.path.realpath(os.path.join(BY_PATH_DIR, link)))
            bay = f"usb {m.group(1)}"
            lun = _LUN_RE.search(link)
            if lun and lun.group(1) != "0":
                bay += f" lun {lun.group(1)}"
            out.setdefault(target, bay[:32])
        return out

    def list_devices(self) -> list[DeviceInfo]:
        bays = self._bay_map()
        devices: list[DeviceInfo] = []
        for disk in self._lsblk():
            if disk.get("type") != "disk":
                continue
            if (disk.get("tran") or "").lower() not in self.transports:
                continue
            if self._excluded(disk) or self._mounted_outside(disk):
                continue
            parts = [c for c in (disk.get("children") or []) if c.get("type") == "part"]
            if any(self._excluded(p) for p in parts):
                continue
            fs_node, part_path = None, None
            if disk.get("fstype"):
                fs_node = disk                      # whole-disk filesystem, no partition table
            else:
                labelled = [p for p in parts if (p.get("label") or "").startswith("321B-")]
                with_fs = [p for p in parts if p.get("fstype")]
                pick = (labelled or with_fs or parts or [None])[0]
                if pick is not None:
                    fs_node, part_path = pick, pick.get("path")
            serial = (disk.get("serial") or "").strip()
            name = disk.get("name") or os.path.basename(disk.get("path") or "")
            devices.append(DeviceInfo(
                key=serial or (disk.get("path") or ""),
                dev_path=disk.get("path") or f"/dev/{name}",
                part_path=part_path,
                serial=serial,
                model=(disk.get("model") or "").strip(),
                size_bytes=int(disk.get("size") or 0),
                fs_type=(fs_node or {}).get("fstype"),
                fs_label=(fs_node or {}).get("label"),
                fs_uuid=(fs_node or {}).get("uuid"),
                mountpoint=(fs_node or {}).get("mountpoint"),
                bay=bays.get(name),
                partitions=len(parts),
            ))
        # Two bridges reporting the same serial would collide: fall back to the path.
        seen: dict[str, int] = {}
        for d in devices:
            seen[d.key] = seen.get(d.key, 0) + 1
        for d in devices:
            if seen[d.key] > 1:
                d.key = d.dev_path
        return devices

    # ── mounting ──────────────────────────────────────────────────────────

    def mount_path_for(self, dev: DeviceInfo) -> str:
        ident = dev.fs_uuid or dev.serial or os.path.basename(dev.dev_path)
        ident = _SAFE_COMPONENT_RE.sub("_", ident).lstrip(".") or "drive"
        return os.path.join(self.mount_root, ident[:128])

    def _live_mountpoints(self, dev: DeviceInfo) -> list[str]:
        """Mount points under MOUNT_ROOT currently backed by this device's filesystem."""
        want = os.path.realpath(dev.fs_device)
        found: list[str] = []
        try:
            with open("/proc/self/mounts", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    fields = line.split()
                    if len(fields) < 2 or not fields[0].startswith("/dev/"):
                        continue
                    src = os.path.realpath(_unescape_mount_field(fields[0]))
                    mp = _unescape_mount_field(fields[1])
                    if src == want and _is_under(mp, self.mount_root):
                        found.append(mp)
        except OSError as exc:
            raise DriveError(f"cannot read mount table: {exc}") from exc
        return found

    def mount(self, dev: DeviceInfo) -> str:
        if not _DEV_RE.match(dev.fs_device):
            raise DriveError(f"refusing to mount unexpected device {dev.fs_device!r}")
        if not dev.has_fs:
            raise DriveError(f"{dev.dev_path} has no filesystem")
        current = self._live_mountpoints(dev)
        if current:
            return current[0]
        target = self.mount_path_for(dev)
        self._helper("mount", dev.fs_device, target, timeout=60)
        if not os.path.ismount(target):
            raise DriveError(f"helper reported success but {target} is not a mount point")
        return target

    def unmount(self, dev: DeviceInfo) -> None:
        targets = set(self._live_mountpoints(dev))
        expected = self.mount_path_for(dev)
        if os.path.ismount(expected):
            targets.add(expected)
        for mp in sorted(targets):
            self._helper("umount", mp, timeout=300)

    def unmount_path(self, mount_path: str) -> None:
        if not _is_under(mount_path, self.mount_root) or os.path.normpath(mount_path) == self.mount_root:
            raise DriveError(f"refusing to unmount {mount_path!r} (outside {self.mount_root})")
        if os.path.ismount(mount_path):
            self._helper("umount", mount_path, timeout=300)

    # ── initialize ────────────────────────────────────────────────────────

    def initialize(self, dev: DeviceInfo, name: str) -> None:
        if not _DISK_RE.match(dev.dev_path):
            raise DriveError(f"refusing to initialize unexpected device {dev.dev_path!r}")
        if not _NAME_RE.match(name or ""):
            raise DriveError(f"invalid drive name {name!r}")
        if self._live_mountpoints(dev):
            raise DriveError(f"{dev.dev_path} is mounted; unmount it first")
        logger.warning("initializing %s (serial %s) as %s", dev.dev_path, dev.serial, fs_label_for(name))
        # The helper re-reads serial and size right before wiping and refuses if the
        # /dev node now names a different disk.
        serial = dev.serial if _SERIAL_ARG_RE.match(dev.serial or "") else "-"
        self._helper("init", dev.dev_path, name, self.owner, serial, str(int(dev.size_bytes or 0)),
                     timeout=900)
