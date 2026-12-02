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
    def initialize(self, dev: DeviceInfo, name: str) -> None:
        """DESTROY everything on dev: one GPT partition, ext4 labelled 321B-<name>,
        root owned by the service user. Leaves the drive unmounted."""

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
