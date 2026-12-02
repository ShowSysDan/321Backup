"""
Simulated drive backend (DRIVE_BACKEND=sim) for development and tests.

Each non-hidden subdirectory of SIM_DRIVE_ROOT is one "device" in the dock:

    SIM_DRIVE_ROOT/<serial>/
        size_bytes   capacity in bytes (absent → 64 GiB)
        label        filesystem label; absent = blank drive (no filesystem)
        fstype       filesystem type (default "ext4" when a label exists)
        fs_uuid      filesystem UUID, written at initialize (created on first sight
                     for hand-made labelled fixtures)
        model, bay   optional, shown in the UI ("bay" also stands in for the
                     /dev/disk/by-path name the dock pin matches)
        vendor       optional
        fsck_exit    optional: exit code the simulated e2fsck -p returns (default 0)
        smart.json   optional: the smartctl -x -j report returned verbatim by smart_report()
        smart        optional: name of a fixture in drives/smart_fixtures/ (e.g.
                     samsung_870evo_degrading); its serial is set to this device's.
                     Neither file = samsung_870evo_healthy (the real drive on headset).
        smart_error  optional: smart_report()/smart_selftest() fail with this text
        .selftest    written by smart_selftest() (the kind of test started)
        .mounted     present only while "mounted"; holds the mount path
        fs/          the filesystem contents

Removing a drive from the dock = deleting or renaming (to a leading '.') its
directory. From the caller's point of view it behaves like the linux backend:
mount() returns a path (<dir>/fs) and is idempotent, unmount() is idempotent,
mountpoint is reported only while mounted, and statvfs() reports the simulated
capacity minus the bytes actually stored under fs/.
"""
from __future__ import annotations

import os
import re
import shutil
import uuid

from .base import DEFAULT_SIM_CAPACITY, DeviceInfo, DriveBackend, DriveError, fs_label_for, parse_marker_text

_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,12}$")
_FIXTURE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
SMART_FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "smart_fixtures")
DEFAULT_SMART_FIXTURE = "samsung_870evo_healthy"
SMART_MAX_BYTES = 4 * 1024 * 1024
MOUNTED_FILE = ".mounted"
FS_DIR = "fs"


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _write(path: str, value: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")
    os.replace(tmp, path)


def _tree_bytes(root: str) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


class SimBackend(DriveBackend):
    name = "sim"

    def __init__(self, root: str, exclude=()):
        self.root = os.path.abspath(root)
        self.exclude = set(exclude or ())
        self.fsck_calls: list[str] = []      # device keys checked (tests look at this)

    def _dir(self, dev: DeviceInfo) -> str:
        d = os.path.abspath(dev.dev_path)
        if os.path.dirname(d) != self.root or not os.path.isdir(d):
            raise DriveError(f"simulated drive {dev.dev_path} is not in the dock")
        return d

    @staticmethod
    def _capacity(d: str) -> int:
        raw = _read(os.path.join(d, "size_bytes"))
        try:
            v = int(raw) if raw else DEFAULT_SIM_CAPACITY
        except ValueError:
            v = DEFAULT_SIM_CAPACITY
        return v if v > 0 else DEFAULT_SIM_CAPACITY

    def list_devices(self) -> list[DeviceInfo]:
        try:
            names = sorted(os.listdir(self.root))
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise DriveError(f"cannot list {self.root}: {exc}") from exc
        out: list[DeviceInfo] = []
        for name in names:
            d = os.path.join(self.root, name)
            if name.startswith(".") or not os.path.isdir(d) or name in self.exclude or d in self.exclude:
                continue
            label = _read(os.path.join(d, "label")) or None
            fstype = _read(os.path.join(d, "fstype")) or ("ext4" if label else None)
            fs_uuid = None
            if fstype:
                fs_uuid = _read(os.path.join(d, "fs_uuid")) or None
                if not fs_uuid:
                    fs_uuid = str(uuid.uuid4())
                    try:
                        _write(os.path.join(d, "fs_uuid"), fs_uuid)
                    except OSError:
                        fs_uuid = None
            mounted = os.path.exists(os.path.join(d, MOUNTED_FILE)) and fstype is not None
            out.append(DeviceInfo(
                key=name, dev_path=d, part_path=None, serial=name,
                model=_read(os.path.join(d, "model")) or "Simulated SSD",
                size_bytes=self._capacity(d),
                fs_type=fstype, fs_label=label, fs_uuid=fs_uuid,
                mountpoint=os.path.join(d, FS_DIR) if mounted else None,
                bay=(_read(os.path.join(d, "bay")) or None),
                partitions=1 if fstype else 0,
                vendor=_read(os.path.join(d, "vendor")) or "",
                by_path=(_read(os.path.join(d, "bay")) or None),
            ))
        return out

    def mount(self, dev: DeviceInfo) -> str:
        d = self._dir(dev)
        if not (_read(os.path.join(d, "label")) or _read(os.path.join(d, "fstype"))):
            raise DriveError(f"{dev.dev_path} has no filesystem")
        path = os.path.join(d, FS_DIR)
        os.makedirs(path, exist_ok=True)
        _write(os.path.join(d, MOUNTED_FILE), path)
        return path

    def unmount(self, dev: DeviceInfo) -> None:
        d = os.path.abspath(dev.dev_path)
        try:
            os.remove(os.path.join(d, MOUNTED_FILE))
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise DriveError(f"unmount {dev.dev_path}: {exc}") from exc

    def unmount_path(self, mount_path: str) -> None:
        d = os.path.dirname(os.path.abspath(mount_path))
        if os.path.dirname(d) != self.root:
            raise DriveError(f"{mount_path} is not a simulated mount path")
        try:
            os.remove(os.path.join(d, MOUNTED_FILE))
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise DriveError(f"unmount {mount_path}: {exc}") from exc

    def initialize(self, dev: DeviceInfo, name: str, erase_foreign: bool = False) -> None:
        if not _NAME_RE.match(name or ""):
            raise DriveError(f"invalid drive name {name!r}")
        d = self._dir(dev)
        if os.path.exists(os.path.join(d, MOUNTED_FILE)):
            raise DriveError(f"{dev.dev_path} is mounted; unmount it first")
        fs = os.path.join(d, FS_DIR)
        has_data = False
        if os.path.isdir(fs):
            with os.scandir(fs) as it:        # closed even when any() stops early
                has_data = any(True for _ in it)
        if not erase_foreign and (has_data or _read(os.path.join(d, "label")) or _read(os.path.join(d, "fstype"))):
            # Same rule as the helper: without the serial confirmation only a really
            # empty device is erased.
            raise DriveError(f"{dev.dev_path} is not empty; confirm erasing it with its serial number")
        shutil.rmtree(os.path.join(d, FS_DIR), ignore_errors=True)
        for f in ("label", "fstype", "fs_uuid"):
            try:
                os.remove(os.path.join(d, f))
            except FileNotFoundError:
                pass
        os.makedirs(os.path.join(d, FS_DIR))
        _write(os.path.join(d, "fstype"), "ext4")
        _write(os.path.join(d, "fs_uuid"), str(uuid.uuid4()))
        _write(os.path.join(d, "label"), fs_label_for(name))

    def probe_marker(self, dev: DeviceInfo) -> dict | None:
        d = self._dir(dev)
        if not (_read(os.path.join(d, "label")) or _read(os.path.join(d, "fstype"))):
            return None
        path = os.path.join(d, FS_DIR, ".321backup", "drive.json")
        if os.path.islink(path) or os.path.islink(os.path.dirname(path)):
            return None
        text = _read(path)
        return parse_marker_text(text) if text else None

    def fsck(self, dev: DeviceInfo) -> tuple[int, str]:
        d = self._dir(dev)
        if os.path.exists(os.path.join(d, MOUNTED_FILE)):
            raise DriveError(f"{dev.dev_path} is mounted; it must be unmounted for a filesystem check")
        if not (_read(os.path.join(d, "label")) or _read(os.path.join(d, "fstype"))):
            raise DriveError(f"{dev.dev_path} has no filesystem")
        self.fsck_calls.append(dev.key)
        raw = _read(os.path.join(d, "fsck_exit")) or "0"
        try:
            code = int(raw)
        except ValueError:
            code = 8
        msg = {0: "clean", 1: "errors corrected"}.get(code, "UNEXPECTED INCONSISTENCY; RUN fsck MANUALLY")
        return code, f"e2fsck -p {dev.key}: {msg} (simulated)"

    def smart_report(self, dev: DeviceInfo) -> dict:
        import json
        d = self._dir(dev)
        err = _read(os.path.join(d, "smart_error"))
        if err:
            raise DriveError(err)
        path, fixture = os.path.join(d, "smart.json"), None
        if not os.path.isfile(path):
            fixture = _read(os.path.join(d, "smart")) or DEFAULT_SMART_FIXTURE
            if not _FIXTURE_RE.match(fixture):
                raise DriveError(f"invalid SMART fixture name {fixture!r}")
            path = os.path.join(SMART_FIXTURES, fixture + ".json")
        try:
            with open(path, "rb") as fh:
                data = json.loads(fh.read(SMART_MAX_BYTES + 1)[:SMART_MAX_BYTES] or b"{}")
        except (OSError, ValueError) as exc:
            raise DriveError(f"simulated smartctl: {exc}") from exc
        if not isinstance(data, dict):
            raise DriveError("simulated smartctl returned no JSON object")
        if fixture is not None:
            data["serial_number"] = dev.serial
        return data

    def smart_selftest(self, dev: DeviceInfo, kind: str = "short") -> str:
        d = self._dir(dev)
        if kind != "short":
            raise DriveError("only short self-tests are allowed")
        err = _read(os.path.join(d, "smart_error"))
        if err:
            raise DriveError(err)
        _write(os.path.join(d, ".selftest"), kind)
        return "Short self-test started (simulated)."

    def statvfs(self, mount_path: str) -> tuple[int, int]:
        mp = os.path.abspath(mount_path)
        d = os.path.dirname(mp)
        if os.path.basename(mp) != FS_DIR or os.path.dirname(d) != self.root:
            return super().statvfs(mount_path)
        cap = self._capacity(d)
        return cap, max(0, cap - _tree_bytes(mp))
