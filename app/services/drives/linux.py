"""
Real-hardware drive backend: SSDs in the Blackmagic dock on headset.

Enumeration needs no privileges:

    lsblk -J -b -o NAME,PATH,SERIAL,VENDOR,MODEL,SIZE,TRAN,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINTS,HOTPLUG

(MOUNTPOINTS lists every mount point of a device; older util-linux without it
falls back to MOUNTPOINT.) A disk is a candidate only if its transport is one of
DRIVE_TRANSPORTS (only "usb" is accepted), it is not listed in DRIVE_EXCLUDE, it
has a size, and nothing on it is mounted outside MOUNT_ROOT (so a system disk can
never be offered, even if it happens to be USB-attached). Whether a candidate is
on the pinned dock (DRIVE_ALLOWED_*) is decided in drive_manager.

Everything that needs root goes through the privileged helper, the only
command the service user may run with sudo. The helper re-checks everything
itself (USB transport, dock pin from /etc/321backup/helper.conf, identity):

    sudo -n /usr/local/sbin/321backup-helper probe  <fsdev>                 read the marker (debugfs, no mount)
    sudo -n /usr/local/sbin/321backup-helper mount  <fsdev> /mnt/321backup/<fs_uuid>
    sudo -n /usr/local/sbin/321backup-helper umount /mnt/321backup/<fs_uuid>
    sudo -n /usr/local/sbin/321backup-helper fsck   <fsdev>                 e2fsck -p, unmounted only
    sudo -n /usr/local/sbin/321backup-helper init   <disk> <name> <owner> <serial|-> <size_bytes> [erase-foreign]
    sudo -n /usr/local/sbin/321backup-helper identify <disk> <seconds> <on_ms> <off_ms>   read-only light blink
    sudo -n /usr/local/sbin/321backup-helper smart <disk>                   read-only SMART report (smartctl JSON)
    sudo -n /usr/local/sbin/321backup-helper smart-test <disk> short        start the SSD's own short self-test

Encryption (LUKS2) goes through the helper too; the keys stay root-only in
/etc/321backup/keys and never reach this process. A passphrase the person just typed
or the app just generated is passed on the helper's stdin, never in argv:

    sudo -n /usr/local/sbin/321backup-helper keystore-status | keystore-init | keystore-rotate | keystore-forget-prev
    sudo -n /usr/local/sbin/321backup-helper recovery-set <id>              (passphrase on stdin)
    sudo -n /usr/local/sbin/321backup-helper luks-dump|header-backup <fsdev>
    sudo -n /usr/local/sbin/321backup-helper luks-test <fsdev> <secret> [slot]
    sudo -n /usr/local/sbin/321backup-helper luks-add <fsdev> <auth> <new> <role> <tag> [label]
    sudo -n /usr/local/sbin/321backup-helper luks-kill <fsdev> <slot>
    sudo -n /usr/local/sbin/321backup-helper luks-retag <fsdev> <slot> <role> <tag> [label]
    sudo -n /usr/local/sbin/321backup-helper encrypt <fsdev> | reencrypt <fsdev> <slot> | crypto-erase <fsdev> <uuid>

<disk> is a /dev/disk/by-id link when the disk has one, so the name the operator
confirmed and the node the helper erases stay bound together.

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
import time

from .base import (DeviceInfo, DriveBackend, DriveBusyError, DriveError, fs_label_for, parse_crypt_progress,
                   parse_marker_text)

logger = logging.getLogger(__name__)

HELPER_PATH = "/usr/local/sbin/321backup-helper"
HELPER_MOUNT_ROOT = "/mnt/321backup"     # hard-coded in the helper as well
BY_PATH_DIR = "/dev/disk/by-path"
BY_ID_DIR = "/dev/disk/by-id"
LSBLK_COLUMNS = "NAME,PATH,SERIAL,VENDOR,MODEL,SIZE,TRAN,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINTS,HOTPLUG"
LSBLK_COLUMNS_OLD = "NAME,PATH,SERIAL,VENDOR,MODEL,SIZE,TRAN,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINT,HOTPLUG"
MARKER_MAX_BYTES = 64 * 1024
SMART_MAX_BYTES = 4 * 1024 * 1024        # the helper cuts its output at the same size
# The helper waits at most 3 s for its lock and gives smartctl 60 s (+5 s to be killed),
# twice at most: 133 s. The app waits a little longer, so the helper always ends first.
SMART_TIMEOUT = 150
HELPER_BUSY_EXIT = 75                    # helper: "another drive operation holds the lock" (EX_TEMPFAIL)
TERM_GRACE_SECONDS = 5                   # on a timeout: SIGTERM first (sudo passes it on), then SIGKILL
CRYPT_LONG_TIMEOUT = 48 * 3600           # encrypt / re-key read and write the whole SSD
KEY_OP_TIMEOUT = 600                     # argon2 key slots take seconds each
# Helper lock waits (deploy/321backup-helper): 20 s for probe, mount, keystore-*, recovery-set,
# luks-dump, luks-retag and header-backup, 120 s for every other verb, then exit 75 (busy).
# Each timeout below is longer than that wait plus the work, so a busy helper is reported
# as DriveBusyError and not as a timeout.
QUICK_TIMEOUT = 60
MOUNT_TIMEOUT = 120                      # + LUKS open (argon2 fallbacks) and a first chown -R
PROGRESS_DIR = "/run/321backup-helper.progress"   # the helper's encrypt / reencrypt progress files
CANCEL_POLL_SECONDS = 2                  # how often a cancellable helper call checks cancel()
CANCEL_WAIT_SECONDS = 3600               # after SIGTERM: a filesystem shrink is never cut short
MAPPER_DIR = "/dev/mapper"
MAPPER_PREFIX = "321b-"
_SECRETS = ("headset", "prev", "recovery")
_ROLES = ("headset", "recovery", "extra")
_TAG_RE = re.compile(r"^[A-Za-z0-9-]{1,40}$")
_LABEL_RE = re.compile(r"^[A-Za-z0-9 ._()-]{1,40}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

_DEV_RE = re.compile(r"^/dev/(sd[a-z]+[0-9]*|nvme[0-9]+n[0-9]+(p[0-9]+)?)$")
_DISK_RE = re.compile(r"^/dev/(sd[a-z]+|nvme[0-9]+n[0-9]+)$")
_SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]")
_SERIAL_BAD_RE = re.compile(r"[^A-Za-z0-9._:-]")          # same rule as the helper's serial_arg()
_BY_ID_RE = re.compile(r"^[A-Za-z0-9._:+@-]{1,200}$")      # must match the helper's valid_byid
_USB_PORT_RE = re.compile(r"-usb-(?:\d+:)?([0-9.]+)")
_LUN_RE = re.compile(r"-scsi-\d+:\d+:\d+:(\d+)$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,12}$")


def _csv(value) -> list[str]:
    return [p.strip() for p in str(value or "").split(",") if p.strip()]


def _unescape_mount_field(s: str) -> str:
    """/proc/mounts escapes space, tab, newline and backslash as \\ooo octal."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def serial_arg(serial: str | None) -> str:
    """The serial as passed to (and compared by) the helper: trimmed, characters other
    than A-Z a-z 0-9 . _ : - replaced by '_', at most 64 characters; '-' when empty.
    The helper applies the same rule to what lsblk reports, so unusual serials are still
    compared instead of being dropped."""
    s = _SERIAL_BAD_RE.sub("_", (serial or "").strip())[:64]
    return s or "-"


def _mountpoints(node: dict) -> list[str]:
    """Every mount point of one lsblk node (MOUNTPOINTS list, or MOUNTPOINT)."""
    mps = node.get("mountpoints")
    if isinstance(mps, list):
        return [m for m in mps if m]
    mp = node.get("mountpoint")
    return [mp] if mp else []


def _is_under(path: str, root: str) -> bool:
    root = os.path.normpath(root)
    path = os.path.normpath(path)
    return path == root or path.startswith(root + os.sep)


class LinuxBackend(DriveBackend):
    name = "linux"

    def __init__(self, mount_root: str = "/mnt/321backup", transports=("usb",), exclude=(),
                 helper: str = HELPER_PATH, owner: str | None = None):
        mount_root = os.path.normpath(mount_root or HELPER_MOUNT_ROOT)
        if mount_root != HELPER_MOUNT_ROOT:
            # The helper only ever mounts under /mnt/321backup. Anything else would also
            # widen which disks count as "mounted only by us" (a MOUNT_ROOT of / would let
            # the system disk through), so it is ignored.
            logger.error("MOUNT_ROOT %s ignored: the linux backend always uses %s",
                         mount_root, HELPER_MOUNT_ROOT)
            mount_root = HELPER_MOUNT_ROOT
        self.mount_root = mount_root
        self.transports = {t.lower() for t in (_csv(transports) if isinstance(transports, str) else transports)}
        if self.transports - {"usb"}:
            logger.error("DRIVE_TRANSPORTS %s: only usb is used (the helper refuses other disks)",
                         ",".join(sorted(self.transports)))
            self.transports = {"usb"}
        self.exclude = set(_csv(exclude) if isinstance(exclude, str) else exclude)
        self.helper = helper
        self.owner = owner or pwd.getpwuid(os.geteuid()).pw_name

    # ── helper / commands ─────────────────────────────────────────────────

    def _run(self, argv: list[str], timeout: int, input: str | None = None,
             cancel=None) -> subprocess.CompletedProcess:
        """Run a command. On a timeout it gets SIGTERM first: sudo passes that on to the
        helper, which then stops too (SIGKILL would kill only sudo and leave the helper
        running as an orphan); SIGKILL follows after TERM_GRACE_SECONDS. ``input`` (a
        passphrase) goes to stdin; without it stdin is /dev/null.

        ``cancel`` (a callable, true once the job was cancelled) is polled every
        CANCEL_POLL_SECONDS; then the command gets SIGTERM and is waited for (up to
        CANCEL_WAIT_SECONDS) so it can stop at a safe point. Such a command runs in its own
        session: sudo does not pass on a signal sent from its own parent's process group."""
        try:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                                    start_new_session=cancel is not None)
        except FileNotFoundError as exc:
            raise DriveError(f"{argv[0]} not found") from exc
        with proc:
            try:
                if cancel is None:
                    out, err = proc.communicate(input=input, timeout=timeout)
                else:
                    out, err = self._communicate_cancellable(proc, input, timeout, cancel)
            except subprocess.TimeoutExpired as exc:
                proc.terminate()
                try:
                    proc.wait(timeout=TERM_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                # Not waiting for the output pipes: a grandchild that ignored the signal
                # may still hold them open; closing them (leaving "with") is enough.
                raise DriveError(f"{' '.join(argv[:4])} timed out after {timeout}s") from exc
        if cancel is not None and getattr(proc, "cancelled", False) and proc.returncode != 0:
            raise DriveError("cancelled; it resumes when started again")
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)

    @staticmethod
    def _communicate_cancellable(proc, input, timeout, cancel):
        """communicate() in CANCEL_POLL_SECONDS steps, asking cancel() in between. Raises
        TimeoutExpired when ``timeout`` (or, after a cancel, CANCEL_WAIT_SECONDS) is over."""
        deadline = time.monotonic() + timeout
        proc.cancelled = False
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            try:
                return proc.communicate(input=input, timeout=min(CANCEL_POLL_SECONDS, left))
            except subprocess.TimeoutExpired:
                input = None          # already written; communicate() keeps the rest
            if not proc.cancelled:
                try:
                    stop = bool(cancel())
                except Exception:     # a broken flag must not end a long encryption
                    logger.exception("cancel check failed")
                    stop = False
                if stop:
                    logger.warning("cancel requested: stopping %s", " ".join(proc.args[2:4]))
                    proc.cancelled = True
                    proc.terminate()
                    deadline = min(deadline, time.monotonic() + CANCEL_WAIT_SECONDS)

    def _helper(self, *args: str, timeout: int = 120, input: str | None = None, cancel=None) -> str:
        argv = ["sudo", "-n", self.helper, *args]
        if cancel is not None:
            res = self._run(argv, timeout, input=input, cancel=cancel)
        else:
            res = self._run(argv, timeout, input=input) if input is not None else self._run(argv, timeout)
        if res.returncode != 0:
            msg = (res.stderr or res.stdout or "").strip().splitlines()
            if res.returncode == HELPER_BUSY_EXIT:
                raise DriveBusyError(f"the helper is busy with another drive operation; try again later "
                                     f"({msg[-1] if msg else 'lock busy'})")
            last = msg[-1] if msg else "no output"
            from app.services.install_check import helper_usage_hint
            hint = helper_usage_hint(args[0], last) if args else None
            if hint:
                raise DriveError(hint)
            raise DriveError(f"helper {args[0]} failed (exit {res.returncode}): {last}")
        return res.stdout

    # ── enumeration ───────────────────────────────────────────────────────

    def _lsblk(self) -> list[dict]:
        res = self._run(["lsblk", "-J", "-b", "-o", LSBLK_COLUMNS], timeout=20)
        if res.returncode != 0 and "unknown column" in (res.stderr or "").lower():
            res = self._run(["lsblk", "-J", "-b", "-o", LSBLK_COLUMNS_OLD], timeout=20)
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
            for mp in _mountpoints(n):
                if mp.startswith("[") or not _is_under(mp, self.mount_root):
                    return True
        return False

    @staticmethod
    def _link_map(directory: str) -> dict[str, list[str]]:
        """Disk name (sdb) → whole-disk link names in a /dev/disk/by-* folder."""
        out: dict[str, list[str]] = {}
        try:
            names = os.listdir(directory)
        except OSError:
            return out
        for link in sorted(names):
            if "-part" in link:
                continue
            target = os.path.basename(os.path.realpath(os.path.join(directory, link)))
            out.setdefault(target, []).append(link)
        return out

    @staticmethod
    def _bay_of(by_path_links: list[str]) -> str | None:
        for link in by_path_links:
            m = _USB_PORT_RE.search(link)
            if not m:
                continue
            bay = f"usb {m.group(1)}"
            lun = _LUN_RE.search(link)
            if lun and lun.group(1) != "0":
                bay += f" lun {lun.group(1)}"
            return bay[:32]
        return None

    @staticmethod
    def _usb_speed(name: str, sys_block: str = "/sys/block", sys_root: str = "/sys/devices") -> int | None:
        """The negotiated speed (Mbit/s) of the USB device a disk hangs off: the nearest
        parent in sysfs with a ``speed`` file (the device, not its interface)."""
        if not name or "/" in name:
            return None
        try:
            path = os.path.realpath(os.path.join(sys_block, name))
        except OSError:
            return None
        for _ in range(16):
            parent = os.path.dirname(path)
            if parent == path or not parent.startswith(sys_root):
                break
            path = parent
            try:
                with open(os.path.join(path, "speed"), encoding="ascii") as f:
                    raw = f.read().strip()
            except OSError:
                continue
            try:
                return int(float(raw))
            except ValueError:
                return None
        return None

    @staticmethod
    def _pick_by_id(links: list[str]) -> str | None:
        good = [l for l in links if _BY_ID_RE.match(l)]
        for prefix in ("usb-", "wwn-", "ata-", "scsi-"):
            for l in good:
                if l.startswith(prefix):
                    return l
        return good[0] if good else None

    def list_devices(self) -> list[DeviceInfo]:
        return self.devices_from_lsblk(self._lsblk(), self._link_map(BY_PATH_DIR), self._link_map(BY_ID_DIR))

    def devices_from_lsblk(self, blockdevices: list[dict], by_path: dict[str, list[str]] | None = None,
                           by_id: dict[str, list[str]] | None = None) -> list[DeviceInfo]:
        """Pure part of list_devices (unit-tested with recorded lsblk output)."""
        by_path = by_path or {}
        by_id = by_id or {}
        devices: list[DeviceInfo] = []
        for disk in blockdevices:
            if disk.get("type") != "disk":
                continue
            if (disk.get("tran") or "").lower() not in self.transports:
                continue
            if not int(disk.get("size") or 0):
                continue                            # empty card-reader slot or a dead bridge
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
            mps = _mountpoints(fs_node or {})
            crypt_path = None
            if ((fs_node or {}).get("fstype") or "").lower() == "crypto_luks":
                # Unlocked: the ext4 (and its mount point) is on the crypt child.
                for child in (fs_node or {}).get("children") or []:
                    if child.get("type") == "crypt":
                        crypt_path = child.get("path")
                        mps = _mountpoints(child) or mps
                        break
            path_links = by_path.get(name, [])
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
                mountpoint=mps[0] if mps else None,
                bay=self._bay_of(path_links),
                partitions=len(parts),
                vendor=(disk.get("vendor") or "").strip(),
                by_path=path_links[0] if path_links else None,
                by_id=self._pick_by_id(by_id.get(name, [])),
                crypt_path=crypt_path,
                link_mbps=self._usb_speed(name),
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
        # The helper requires the mount folder to be named after the filesystem UUID.
        ident = dev.fs_uuid or dev.serial or os.path.basename(dev.dev_path)
        ident = _SAFE_COMPONENT_RE.sub("_", ident).lstrip(".") or "drive"
        return os.path.join(self.mount_root, ident[:128])

    def _sources(self, dev: DeviceInfo, stale: bool = False) -> set[str]:
        """Block devices a mount of this drive can come from: the partition, and for an
        encrypted drive its 321b-<uuid> mapping. A mapping left from before the drive was
        pulled (backed by its old device name) counts only with ``stale`` (unmounting):
        otherwise mount() would return its dead mount point and fsck/encrypt would refuse
        a drive that is not mounted at all; the helper clears such a mapping itself."""
        out = {os.path.realpath(dev.fs_device)}
        if dev.crypt_path:
            out.add(os.path.realpath(dev.crypt_path))
        if dev.encrypted and dev.fs_uuid and _UUID_RE.match(dev.fs_uuid):
            mapper = os.path.join(MAPPER_DIR, MAPPER_PREFIX + dev.fs_uuid)
            if os.path.exists(mapper) and (stale or self._mapper_backed_by(mapper, dev.fs_device)):
                out.add(os.path.realpath(mapper))
        return out

    @staticmethod
    def _mapper_backed_by(mapper: str, fs_device: str) -> bool:
        dm = os.path.basename(os.path.realpath(mapper))
        part = os.path.basename(os.path.realpath(fs_device))
        return os.path.exists(os.path.join("/sys/block", dm, "slaves", part))

    def _live_mountpoints(self, dev: DeviceInfo, stale: bool = False) -> list[str]:
        """Mount points under MOUNT_ROOT currently backed by this device's filesystem."""
        want = self._sources(dev, stale)
        found: list[str] = []
        try:
            with open("/proc/self/mounts", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    fields = line.split()
                    if len(fields) < 2 or not fields[0].startswith("/dev/"):
                        continue
                    src = os.path.realpath(_unescape_mount_field(fields[0]))
                    mp = _unescape_mount_field(fields[1])
                    if src in want and _is_under(mp, self.mount_root):
                        found.append(mp)
        except OSError as exc:
            raise DriveError(f"cannot read mount table: {exc}") from exc
        return found

    def mount(self, dev: DeviceInfo) -> str:
        if not _DEV_RE.match(dev.fs_device):
            raise DriveError(f"refusing to mount unexpected device {dev.fs_device!r}")
        if not dev.has_fs or not dev.fs_uuid:
            raise DriveError(f"{dev.dev_path} has no filesystem with a UUID")
        current = self._live_mountpoints(dev)
        if current:
            return current[0]
        target = self.mount_path_for(dev)
        self._helper("mount", dev.fs_device, target, timeout=MOUNT_TIMEOUT)
        if not os.path.ismount(target):
            raise DriveError(f"helper reported success but {target} is not a mount point")
        return target

    def unmount(self, dev: DeviceInfo) -> None:
        targets = set(self._live_mountpoints(dev, stale=True))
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

    def init_argv(self, dev: DeviceInfo, name: str, erase_foreign: bool = False,
                  encrypt: bool = False) -> list[str]:
        """Helper arguments for initialize (pure; unit-tested)."""
        if not _DISK_RE.match(dev.dev_path):
            raise DriveError(f"refusing to initialize unexpected device {dev.dev_path!r}")
        if not _NAME_RE.match(name or ""):
            raise DriveError(f"invalid drive name {name!r}")
        if not int(dev.size_bytes or 0):
            raise DriveError(f"{dev.dev_path} reports no size")
        # A by-id name binds the identity the operator confirmed to the node the helper
        # erases; the helper resolves it and re-checks serial and size itself.
        disk = os.path.join(BY_ID_DIR, dev.by_id) if dev.by_id and _BY_ID_RE.match(dev.by_id) else dev.dev_path
        argv = ["init", disk, name, self.owner, serial_arg(dev.serial), str(int(dev.size_bytes))]
        if erase_foreign:
            argv.append("erase-foreign")
        if encrypt:
            argv.append("encrypt")
        return argv

    def initialize(self, dev: DeviceInfo, name: str, erase_foreign: bool = False,
                   encrypt: bool = False) -> None:
        argv = self.init_argv(dev, name, erase_foreign, encrypt)
        if self._live_mountpoints(dev):
            raise DriveError(f"{dev.dev_path} is mounted; unmount it first")
        logger.warning("initializing %s (serial %s) as %s", dev.dev_path, dev.serial, fs_label_for(name))
        self._helper(*argv, timeout=900)

    # ── identify (blink the bay light by reading) ─────────────────────────

    @staticmethod
    def identify_argv(dev: DeviceInfo, seconds: int, on_ms: int, off_ms: int) -> list[str]:
        """Helper arguments for identify (pure; unit-tested). The helper re-checks all of
        them, and that the disk is a USB disk on the pinned dock."""
        if not _DISK_RE.match(dev.dev_path or ""):
            raise DriveError(f"refusing to identify unexpected device {dev.dev_path!r}")
        for what, v, lo, hi in (("seconds", seconds, 1, 300), ("on_ms", on_ms, 100, 5000),
                                ("off_ms", off_ms, 100, 5000)):
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise DriveError(f"identify {what} must be {lo}-{hi}, not {v!r}")
        return ["identify", dev.dev_path, str(seconds), str(on_ms), str(off_ms)]

    def identify_process(self, dev: DeviceInfo, seconds: int, on_ms: int, off_ms: int):
        argv = ["sudo", "-n", self.helper, *self.identify_argv(dev, seconds, on_ms, off_ms)]
        try:
            # Own session: sudo only relays SIGTERM from a process outside the command's
            # process group, and stop() must reach the helper so it kills its dd.
            # stdout: the helper prints "blinking" once its checks passed (see identify._wait_ready).
            return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, close_fds=True,
                                    start_new_session=True)
        except OSError as exc:
            raise DriveError(f"cannot start the helper: {exc}") from exc

    # ── SMART (read-only report, short self-test) ─────────────────────────

    @staticmethod
    def smart_argv(dev: DeviceInfo, selftest: bool = False) -> list[str]:
        """Helper arguments for smart / smart-test (pure; unit-tested). The helper re-checks
        them, and that the disk is a USB disk on the pinned dock and not a system disk."""
        if not _DISK_RE.match(dev.dev_path or ""):
            raise DriveError(f"refusing to read SMART of unexpected device {dev.dev_path!r}")
        return ["smart-test", dev.dev_path, "short"] if selftest else ["smart", dev.dev_path]

    def smart_report(self, dev: DeviceInfo) -> dict:
        out = self._helper(*self.smart_argv(dev), timeout=SMART_TIMEOUT)
        if len(out.encode("utf-8", "replace")) >= SMART_MAX_BYTES:
            raise DriveError("smartctl output is too large")
        try:
            data = json.loads(out or "")
        except ValueError as exc:
            raise DriveError(f"smartctl returned invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise DriveError("smartctl returned no JSON object")
        return data

    def smart_selftest(self, dev: DeviceInfo, kind: str = "short") -> str:
        if kind != "short":
            raise DriveError("only short self-tests are allowed")
        out = self._helper(*self.smart_argv(dev, selftest=True), timeout=SMART_TIMEOUT)
        lines = [l for l in (out or "").strip().splitlines() if l.strip()]
        return lines[-1] if lines else "self-test started"

    # ── encryption (LUKS2) ────────────────────────────────────────────────

    @staticmethod
    def _fsdev(dev: DeviceInfo) -> str:
        if not _DEV_RE.match(dev.fs_device or ""):
            raise DriveError(f"refusing unexpected device {dev.fs_device!r}")
        return dev.fs_device

    def keystore_status(self) -> dict:
        out = self._helper("keystore-status", timeout=QUICK_TIMEOUT)
        try:
            data = json.loads(out or "{}")
        except ValueError as exc:
            raise DriveError(f"keystore-status returned invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise DriveError("keystore-status returned no JSON object")
        return data

    def keystore_init(self) -> str:
        return self._helper("keystore-init", timeout=QUICK_TIMEOUT).strip()

    def keystore_rotate(self) -> str:
        return self._helper("keystore-rotate", timeout=QUICK_TIMEOUT).strip()

    def keystore_forget_prev(self) -> str:
        return self._helper("keystore-forget-prev", timeout=QUICK_TIMEOUT).strip()

    def recovery_set(self, passphrase: str, rid: str) -> str:
        if not _TAG_RE.match(rid or ""):
            raise DriveError(f"invalid recovery id {rid!r}")
        return self._helper("recovery-set", rid, timeout=QUICK_TIMEOUT, input=passphrase).strip()

    def luks_dump(self, dev: DeviceInfo) -> dict:
        return parse_luks_dump(self._helper("luks-dump", self._fsdev(dev), timeout=QUICK_TIMEOUT))

    def luks_test(self, dev: DeviceInfo, secret: str, passphrase: str | None = None,
                  slot: int | None = None) -> int | None:
        if secret not in (*_SECRETS, "stdin"):
            raise DriveError(f"invalid secret {secret!r}")
        if secret == "stdin" and not passphrase:
            raise DriveError("no passphrase given")
        argv = ["luks-test", self._fsdev(dev), secret]
        if slot is not None:
            argv.append(str(int(slot)))
        out = self._helper(*argv, timeout=KEY_OP_TIMEOUT,
                           input=passphrase if secret == "stdin" else None).strip().splitlines()
        last = out[-1].strip() if out else "none"
        return int(last) if last.isdigit() else None

    def luks_add(self, dev: DeviceInfo, auth: str, new: str, role: str, tag: str, label: str = "",
                 passphrase: str | None = None) -> int:
        if auth not in _SECRETS or new not in ("headset", "recovery", "stdin") or role not in _ROLES:
            raise DriveError("invalid key arguments")
        if not _TAG_RE.match(tag or "") or (label and not _LABEL_RE.match(label)):
            raise DriveError("invalid key tag or label")
        argv = ["luks-add", self._fsdev(dev), auth, new, role, tag] + ([label] if label else [])
        out = self._helper(*argv, timeout=KEY_OP_TIMEOUT,
                           input=passphrase if new == "stdin" else None).strip().splitlines()
        last = out[-1].strip() if out else ""
        if not last.isdigit():
            raise DriveError(f"luks-add did not report a key slot ({last or 'no output'})")
        return int(last)

    def luks_kill(self, dev: DeviceInfo, slot: int) -> None:
        self._helper("luks-kill", self._fsdev(dev), str(int(slot)), timeout=KEY_OP_TIMEOUT)

    def luks_retag(self, dev: DeviceInfo, slot: int, role: str, tag: str, label: str = "") -> None:
        if role not in _ROLES or not _TAG_RE.match(tag or "") or (label and not _LABEL_RE.match(label)):
            raise DriveError("invalid key tag or label")
        self._helper("luks-retag", self._fsdev(dev), str(int(slot)), role, tag,
                     *([label] if label else []), timeout=QUICK_TIMEOUT)

    def header_backup(self, dev: DeviceInfo) -> str:
        return self._helper("header-backup", self._fsdev(dev), timeout=QUICK_TIMEOUT).strip()

    def encrypt(self, dev: DeviceInfo, cancel=None) -> str:
        if self._live_mountpoints(dev):
            raise DriveError(f"{dev.dev_path} is mounted; it must be unmounted to be encrypted")
        return self._helper("encrypt", self._fsdev(dev), timeout=CRYPT_LONG_TIMEOUT, cancel=cancel).strip()

    def reencrypt(self, dev: DeviceInfo, slot: int, cancel=None) -> str:
        if self._live_mountpoints(dev):
            raise DriveError(f"{dev.dev_path} is mounted; it must be unmounted for a new master key")
        return self._helper("reencrypt", self._fsdev(dev), str(int(slot)), timeout=CRYPT_LONG_TIMEOUT,
                            cancel=cancel).strip()

    def crypt_progress(self, dev: DeviceInfo) -> dict | None:
        path = os.path.join(PROGRESS_DIR, os.path.basename(self._fsdev(dev)) + ".json")
        try:
            with open(path, "rb") as f:
                mtime = os.fstat(f.fileno()).st_mtime
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 4096))
                text = f.read().decode("utf-8", "replace")
        except OSError:
            return None
        p = parse_crypt_progress(text)
        if p is not None:
            p["mtime"] = mtime
        return p

    def crypto_erase(self, dev: DeviceInfo, uuid: str) -> str:
        if not _UUID_RE.match(uuid or ""):
            raise DriveError(f"invalid UUID {uuid!r}")
        if self._live_mountpoints(dev):
            raise DriveError(f"{dev.dev_path} is mounted")
        return self._helper("crypto-erase", self._fsdev(dev), uuid, timeout=300).strip()

    # ── marker probe / fsck ───────────────────────────────────────────────

    def probe_marker(self, dev: DeviceInfo) -> dict | None:
        if not _DEV_RE.match(dev.fs_device):
            raise DriveError(f"refusing to probe unexpected device {dev.fs_device!r}")
        if not dev.has_fs:
            return None
        out = self._helper("probe", dev.fs_device, timeout=QUICK_TIMEOUT)
        if len(out.encode("utf-8", "replace")) > MARKER_MAX_BYTES:
            return None
        return parse_marker_text(out)

    def fsck(self, dev: DeviceInfo) -> tuple[int, str]:
        if not _DEV_RE.match(dev.fs_device):
            raise DriveError(f"refusing to check unexpected device {dev.fs_device!r}")
        if self._live_mountpoints(dev):
            raise DriveError(f"{dev.dev_path} is mounted; it must be unmounted for a filesystem check")
        out = self._helper("fsck", dev.fs_device, timeout=3600)
        return parse_fsck_output(out)


def parse_fsck_output(out: str) -> tuple[int, str]:
    """The helper prints e2fsck's output and then 'e2fsck-exit=<n>' as its last line."""
    code = None
    lines = (out or "").strip().splitlines()
    for line in reversed(lines):
        m = re.match(r"^e2fsck-exit=(\d{1,3})$", line.strip())
        if m:
            code = int(m.group(1))
            break
    if code is None:
        raise DriveError("e2fsck result missing from the helper output")
    tail = "\n".join(l for l in lines if not l.startswith("e2fsck-exit="))[-2000:]
    return code, tail


def parse_luks_dump(out: str) -> dict:
    """Helper luks-dump output (uuid=, label=, ---json---, LUKS2 metadata) → dict with
    keyslots (numbers of the usable ones), 321backup tokens and the reencrypt flag."""
    head, sep, body = (out or "").partition("---json---")
    if not sep:
        raise DriveError("luks-dump output is incomplete")
    info = {}
    for line in head.splitlines():
        k, _, v = line.partition("=")
        info[k.strip()] = v.strip()
    try:
        meta = json.loads(body or "{}")
    except ValueError as exc:
        raise DriveError(f"luks-dump returned invalid JSON: {exc}") from exc
    return luks_meta_summary(meta, info.get("uuid", ""), info.get("label", ""))


def luks_meta_summary(meta: dict, uuid: str, label: str) -> dict:
    slots = sorted(int(k) for k, v in (meta.get("keyslots") or {}).items()
                   if str(k).isdigit() and (v or {}).get("type") == "luks2")
    reenc = any((v or {}).get("type") == "reencrypt" for v in (meta.get("keyslots") or {}).values())
    tokens = {}
    for tid, t in (meta.get("tokens") or {}).items():
        if (t or {}).get("type") == "321backup":
            tokens[str(tid)] = {"keyslots": [int(k) for k in t.get("keyslots") or [] if str(k).isdigit()],
                                "role": t.get("role"), "tag": t.get("tag"), "label": t.get("label") or "",
                                "created": t.get("created")}
    return {"uuid": uuid, "label": label, "keyslots": slots, "tokens": tokens, "reencrypt": reenc}
