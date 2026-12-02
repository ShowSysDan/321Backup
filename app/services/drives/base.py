"""
Drive backend contract.

A *backend* knows how to enumerate the SSDs sitting in the dock, mount and
unmount the filesystem on one of them, initialize (wipe + format) one, and
report filesystem space. Everything above this layer (drive_manager, sync,
scrub, restore) only ever talks to a DriveBackend, so the same code runs
against real hardware (linux.py) and against plain directories (sim.py).

DeviceInfo describes one physical device as seen *right now*; it is a value
object re-created on every list_devices() call and never persisted.
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass

LABEL_PREFIX = "321B-"
# ext4 volume labels hold at most 16 bytes; "321B-" leaves 11 for the name.
# The full drive name always lives in the marker file, the label is only a tag.
MAX_LABEL_LEN = 16
DEFAULT_SIM_CAPACITY = 64 * 1024 ** 3


class DriveError(Exception):
    """A drive operation failed (mount, unmount, initialize, enumerate)."""


class DriveBusyError(DriveError):
    """The helper is busy with another drive operation (it holds its lock); nothing was
    done and the same request can simply be tried again later (helper exit code 75)."""


FSCK_OK_MAX = 2          # e2fsck exit codes 0..2: the filesystem is consistent now


def parse_marker_text(text: str) -> dict | None:
    """drive.json text → dict with a string "uuid", else None (shared by both backends)."""
    import json
    import uuid as uuidlib
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("uuid"), str):
        return None
    try:
        uuidlib.UUID(data["uuid"])
    except ValueError:
        return None
    return data


def fs_label_for(name: str) -> str:
    """Filesystem label written at initialize: '321B-' + name, cut to the ext4 limit."""
    return (LABEL_PREFIX + name)[:MAX_LABEL_LEN]


@dataclass
class DeviceInfo:
    key: str                    # stable id for this physical device in this session (serial or path)
    dev_path: str               # /dev/sdX (linux) or the simulated drive directory
    part_path: str | None       # partition carrying the fs (/dev/sdX1); None = whole-disk fs / sim
    serial: str
    model: str
    size_bytes: int
    fs_type: str | None
    fs_label: str | None
    fs_uuid: str | None
    mountpoint: str | None
    bay: str | None
    partitions: int = 0         # number of partitions on the disk (helps tell blank from foreign)
    vendor: str = ""            # lsblk VENDOR (USB bridge / SSD vendor)
    by_path: str | None = None  # /dev/disk/by-path link name of the disk (sim: the "bay" file)
    by_id: str | None = None    # /dev/disk/by-id link name of the disk (prefers usb-*/wwn-*)

    @property
    def is_321(self) -> bool:
        return bool(self.fs_label and self.fs_label.startswith(LABEL_PREFIX))

    @property
    def has_fs(self) -> bool:
        return bool(self.fs_type or self.fs_label)

    @property
    def is_blank(self) -> bool:
        """No filesystem, no label and no partitions: nothing to lose by initializing it."""
        return not self.has_fs and self.partitions == 0

    @property
    def fs_device(self) -> str:
        """The block device (or sim dir) that holds the filesystem."""
        return self.part_path or self.dev_path

    def to_dict(self) -> dict:
        d = asdict(self)
        d["is_321"] = self.is_321
        return d


class DriveBackend(ABC):
    """Interface every drive backend implements. All methods may raise DriveError."""

    name = "base"

    @abstractmethod
    def list_devices(self) -> list[DeviceInfo]:
        """Every candidate dock device currently present (system disks never appear)."""

    @abstractmethod
    def mount(self, dev: DeviceInfo) -> str:
        """Mount the device's filesystem and return the mount path. Idempotent."""

    @abstractmethod
    def unmount(self, dev: DeviceInfo) -> None:
        """Flush and unmount the device's filesystem. Idempotent (no-op if not mounted)."""

    @abstractmethod
    def unmount_path(self, mount_path: str) -> None:
        """Unmount whatever is mounted at mount_path (used when the device itself vanished)."""

    @abstractmethod
    def initialize(self, dev: DeviceInfo, name: str, erase_foreign: bool = False) -> None:
        """DESTROY everything on dev: one GPT partition, ext4 labelled 321B-<name>,
        root owned by the service user. Leaves the drive unmounted.

        Without ``erase_foreign`` the device must really be empty (no signature, first
        and last MiB zero, checked as root by the helper); the app only passes True
        after the operator typed the device's serial."""

    @abstractmethod
    def probe_marker(self, dev: DeviceInfo) -> dict | None:
        """Read <fs>/.321backup/drive.json WITHOUT mounting the filesystem read-write
        (linux: debugfs -c, user space, read-only). Returns the parsed JSON object or
        None when there is no readable marker. Raises DriveError when the device cannot
        be read at all."""

    @abstractmethod
    def fsck(self, dev: DeviceInfo) -> tuple[int, str]:
        """Run ``e2fsck -p`` (automatic, safe repairs only) on the unmounted filesystem.
        Returns (exit code, last output lines). 0 = clean, 1 = errors fixed, 2 = fixed
        (reboot advised), >= 4 = errors left that need a person. Raises DriveError when
        e2fsck could not run at all (device busy, mounted, gone, not a 321B filesystem)."""

    def identify_process(self, dev: DeviceInfo, seconds: int, on_ms: int, off_ms: int):
        """Start blinking the dock light of ``dev`` by READING from it (never writing):
        on_ms of continuous reads, off_ms without I/O, for ``seconds``. Returns the
        running subprocess.Popen (the caller stops and reaps it), or None when the
        backend has nothing to run (sim: the state is only recorded)."""
        return None

    def smart_report(self, dev: DeviceInfo) -> dict:
        """READ-ONLY: the disk's SMART/health report as smartctl's JSON (``smartctl -x -j``),
        parsed into a dict. Raises DriveError when it cannot be read."""
        raise DriveError(f"SMART is not available with the {self.name} backend")

    def smart_selftest(self, dev: DeviceInfo, kind: str = "short") -> str:
        """Start the drive's own short self-test (runs inside the SSD, changes no data).
        Returns smartctl's message. Raises DriveError when it could not be started."""
        raise DriveError(f"SMART self-tests are not available with the {self.name} backend")

    def statvfs(self, mount_path: str) -> tuple[int, int]:
        """(fs_total_bytes, fs_free_bytes) for the filesystem mounted at mount_path.
        Free is what an unprivileged writer can use (f_bavail)."""
        try:
            st = os.statvfs(mount_path)
        except OSError as exc:
            raise DriveError(f"statvfs {mount_path}: {exc}") from exc
        return st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize

    def find(self, key: str) -> DeviceInfo | None:
        """Convenience: the present device with this key, or None."""
        for dev in self.list_devices():
            if dev.key == key:
                return dev
        return None
