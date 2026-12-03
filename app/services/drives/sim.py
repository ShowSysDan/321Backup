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
        luks.json    present when the drive is "encrypted" (fstype crypto_LUKS): key slots
                     (hashes of the secrets), 321backup tokens, an unfinished encryption
        crypt_interrupt  optional fault: the next encrypt/reencrypt stops half way
                     (the file is removed) and must be resumed

The simulated key store (headset/previous/recovery keys, header backups) is
SIM_DRIVE_ROOT/.keys/, the stand-in for /etc/321backup/keys. Encrypted drives keep
their files under fs/ as before; mount, probe and fsck simply refuse when none of the
stored keys opens a slot, or while an encryption / re-key is unfinished.

Removing a drive from the dock = deleting or renaming (to a leading '.') its
directory. From the caller's point of view it behaves like the linux backend:
mount() returns a path (<dir>/fs) and is idempotent, unmount() is idempotent,
mountpoint is reported only while mounted, and statvfs() reports the simulated
capacity minus the bytes actually stored under fs/.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import uuid
from datetime import datetime, timezone

from .base import (DEFAULT_SIM_CAPACITY, DeviceInfo, DriveBackend, DriveError, fs_label_for, parse_crypt_progress,
                   parse_marker_text)

_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,12}$")
_FIXTURE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
SMART_FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "smart_fixtures")
DEFAULT_SMART_FIXTURE = "samsung_870evo_healthy"
SMART_MAX_BYTES = 4 * 1024 * 1024
MOUNTED_FILE = ".mounted"
FS_DIR = "fs"
LUKS_FILE = "luks.json"
KEYS_DIR = ".keys"
LUKS_TYPE = "crypto_LUKS"
MAX_SLOTS = 32
_TAG_RE = re.compile(r"^[A-Za-z0-9-]{1,40}$")
_LABEL_RE = re.compile(r"^[A-Za-z0-9 ._()-]{1,40}$")
_PASS_RE = re.compile(r"^[A-Z2-9]{4}(-[A-Z2-9]{4}){5}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _h(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _int_or_none(value) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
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
                link_mbps=_int_or_none(_read(os.path.join(d, "usb_speed"))),
            ))
        return out

    def mount(self, dev: DeviceInfo) -> str:
        d = self._dir(dev)
        if not (_read(os.path.join(d, "label")) or _read(os.path.join(d, "fstype"))):
            raise DriveError(f"{dev.dev_path} has no filesystem")
        self._unlock(d)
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

    def initialize(self, dev: DeviceInfo, name: str, erase_foreign: bool = False,
                   encrypt: bool = False) -> None:
        if not _NAME_RE.match(name or ""):
            raise DriveError(f"invalid drive name {name!r}")
        d = self._dir(dev)
        if encrypt:
            if not self._key("headset"):
                raise DriveError("no headset key stored (keystore-init)")
            if not self._key("recovery"):
                raise DriveError("set a recovery passphrase first")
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
        for f in ("label", "fstype", "fs_uuid", LUKS_FILE):
            try:
                os.remove(os.path.join(d, f))
            except FileNotFoundError:
                pass
        os.makedirs(os.path.join(d, FS_DIR))
        _write(os.path.join(d, "fstype"), "ext4")
        _write(os.path.join(d, "fs_uuid"), str(uuid.uuid4()))
        _write(os.path.join(d, "label"), fs_label_for(name))
        if encrypt:
            self._format_luks(d)
            self._header_backup(d)

    def probe_marker(self, dev: DeviceInfo) -> dict | None:
        d = self._dir(dev)
        if not (_read(os.path.join(d, "label")) or _read(os.path.join(d, "fstype"))):
            return None
        self._unlock(d)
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
        self._unlock(d)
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

    # ── simulated encryption ──────────────────────────────────────────────

    @property
    def _keys(self) -> str:
        return os.path.join(self.root, KEYS_DIR)

    def _key(self, which: str) -> str | None:
        name = {"headset": "headset", "prev": "headset-prev", "recovery": "recovery"}.get(which)
        if not name:
            raise DriveError(f"invalid secret {which!r}")
        return _read(os.path.join(self._keys, name + ".key")) or None

    def _key_info(self, which: str) -> dict | None:
        name = {"headset": "headset", "prev": "headset-prev", "recovery": "recovery"}[which]
        if not self._key(which):
            return None
        line = _read(os.path.join(self._keys, name + ".id")) or ""
        kid, _, created = line.partition(" ")
        return {"id": kid, "created": created}

    def _store_key(self, name: str, value: str, kid: str) -> None:
        os.makedirs(self._keys, exist_ok=True)
        _write(os.path.join(self._keys, name + ".key"), value)
        _write(os.path.join(self._keys, name + ".id"), f"{kid} {_now_iso()}")

    @staticmethod
    def _luks_path(d: str) -> str:
        return os.path.join(d, LUKS_FILE)

    def _luks(self, d: str) -> dict:
        if (_read(os.path.join(d, "fstype")) or "").lower() != LUKS_TYPE.lower():
            raise DriveError(f"{d} is not encrypted")
        try:
            with open(self._luks_path(d), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise DriveError(f"cannot read the simulated LUKS header of {d}: {exc}") from exc
        data.setdefault("slots", {})
        data.setdefault("tokens", {})
        data.setdefault("reencrypt", None)
        return data

    def _save_luks(self, d: str, data: dict) -> None:
        _write(self._luks_path(d), json.dumps(data, sort_keys=True))

    @staticmethod
    def _slot_for(data: dict, secret: str | None, slot: int | None = None) -> int | None:
        if not secret:
            return None
        hv = _h(secret)
        for k, v in sorted(data["slots"].items(), key=lambda kv: int(kv[0])):
            if v == hv and (slot is None or int(k) == slot):
                return int(k)
        return None

    @staticmethod
    def _add_slot(data: dict, secret: str) -> int:
        for n in range(MAX_SLOTS):
            if str(n) not in data["slots"]:
                data["slots"][str(n)] = _h(secret)
                return n
        raise DriveError("no free key slot")

    @staticmethod
    def _token_set(data: dict, slot: int, role: str, tag: str, label: str = "") -> None:
        for tid in [t for t, v in data["tokens"].items() if v.get("keyslots") in ([str(slot)], [])]:
            del data["tokens"][tid]
        n = 0
        while str(n) in data["tokens"]:
            n += 1
        data["tokens"][str(n)] = {"type": "321backup", "keyslots": [str(slot)], "role": role,
                                  "tag": tag, "label": label, "created": _now_iso()}

    def _ensure_recovery(self, data: dict) -> None:
        rec = self._key("recovery")
        if not rec:
            return
        slot = self._slot_for(data, rec)
        if slot is None:
            slot = self._add_slot(data, rec)
        info = self._key_info("recovery") or {}
        self._token_set(data, slot, "recovery", info.get("id") or "recovery")

    def _ensure_headset(self, data: dict, what: str) -> None:
        """Like the helper's ensure_headset_slot: headset's current key must open the
        drive; add it through the previous key when only that one does."""
        hs = self._slot_for(data, self._key("headset"))
        if hs is None:
            if self._slot_for(data, self._key("prev")) is None:
                raise DriveError(f"neither headset's key nor the previous one opens {what}")
            hs = self._add_slot(data, self._key("headset"))
        self._token_set(data, hs, "headset", (self._key_info("headset") or {}).get("id") or "headset")

    def _opens_with_headset(self, data: dict) -> bool:
        return any(self._slot_for(data, self._key(w)) is not None for w in ("headset", "prev"))

    def _unlock(self, d: str) -> None:
        """mount/probe/fsck of an encrypted drive: some stored key must open it."""
        if (_read(os.path.join(d, "fstype")) or "").lower() != LUKS_TYPE.lower():
            return
        data = self._luks(d)
        if data.get("reencrypt"):
            raise DriveError(f"{d} is being encrypted or re-keyed and that has not finished; "
                             "321Backup resumes it first")
        for which in ("headset", "prev", "recovery"):
            if self._slot_for(data, self._key(which)) is not None:
                return
        raise DriveError(f"none of the keys stored on headset opens {d}; add headset's key "
                         "with the recovery passphrase (Keys page)")

    def _format_luks(self, d: str) -> None:
        data = {"slots": {}, "tokens": {}, "reencrypt": None, "master": secrets.token_hex(8)}
        hs = self._add_slot(data, self._key("headset"))
        self._token_set(data, hs, "headset", (self._key_info("headset") or {}).get("id") or "headset")
        self._ensure_recovery(data)
        self._save_luks(d, data)
        _write(os.path.join(d, "fstype"), LUKS_TYPE)

    def _header_backup(self, d: str) -> str:
        fs_uuid = _read(os.path.join(d, "fs_uuid")) or "unknown"
        hdir = os.path.join(self._keys, "headers")
        os.makedirs(hdir, exist_ok=True)
        path = os.path.join(hdir, fs_uuid + ".img")
        shutil.copyfile(self._luks_path(d), path)
        return path

    def _interrupted(self, d: str) -> bool:
        f = os.path.join(d, "crypt_interrupt")
        if os.path.exists(f):
            os.remove(f)
            return True
        return False

    def _check_unmounted(self, d: str, dev: DeviceInfo) -> None:
        if os.path.exists(os.path.join(d, MOUNTED_FILE)):
            raise DriveError(f"{dev.dev_path} is mounted")

    def keystore_status(self) -> dict:
        if not os.path.isdir(self._keys):
            return {"cryptsetup": "sim", "headset": None, "prev": None, "recovery": None,
                    "problem": "no key store yet"}
        return {"cryptsetup": "sim", "headset": self._key_info("headset"), "prev": self._key_info("prev"),
                "recovery": self._key_info("recovery"), "problem": ""}

    def keystore_init(self) -> str:
        if self._key("headset"):
            return "headset key exists"
        k = secrets.token_hex(64)
        self._store_key("headset", k, _h(k)[:12])
        return "headset key created"

    def keystore_rotate(self) -> str:
        if not self._key("headset"):
            raise DriveError("there is no headset key to replace")
        if not self._key("recovery"):
            raise DriveError("set a recovery passphrase first: drives that are away get the new headset key through it")
        if self._key("prev"):
            raise DriveError("a previous headset key is still kept; forget it first")
        os.replace(os.path.join(self._keys, "headset.key"), os.path.join(self._keys, "headset-prev.key"))
        os.replace(os.path.join(self._keys, "headset.id"), os.path.join(self._keys, "headset-prev.id"))
        k = secrets.token_hex(64)
        self._store_key("headset", k, _h(k)[:12])
        return "headset key replaced; the previous one is kept until every drive has the new one"

    def keystore_forget_prev(self) -> str:
        for f in ("headset-prev.key", "headset-prev.id"):
            try:
                os.remove(os.path.join(self._keys, f))
            except FileNotFoundError:
                pass
        return "previous headset key deleted"

    def recovery_set(self, passphrase: str, rid: str) -> str:
        if not _TAG_RE.match(rid or ""):
            raise DriveError(f"invalid recovery id {rid!r}")
        if not _PASS_RE.match(passphrase or ""):
            raise DriveError("the passphrase does not have the expected format")
        if not os.path.isdir(self._keys):
            raise DriveError("no key store yet")
        self._store_key("recovery", passphrase, rid)
        return "recovery passphrase stored"

    def luks_dump(self, dev: DeviceInfo) -> dict:
        d = self._dir(dev)
        data = self._luks(d)
        tokens = {tid: {"keyslots": [int(k) for k in t.get("keyslots") or []], "role": t.get("role"),
                        "tag": t.get("tag"), "label": t.get("label") or "", "created": t.get("created")}
                  for tid, t in data["tokens"].items()}
        return {"uuid": _read(os.path.join(d, "fs_uuid")) or "", "label": _read(os.path.join(d, "label")) or "",
                "keyslots": sorted(int(k) for k in data["slots"]), "tokens": tokens,
                "reencrypt": bool(data.get("reencrypt"))}

    def luks_test(self, dev: DeviceInfo, secret: str, passphrase: str | None = None,
                  slot: int | None = None) -> int | None:
        d = self._dir(dev)
        data = self._luks(d)
        if secret == "stdin":
            if not passphrase:
                raise DriveError("empty passphrase refused")
            value = passphrase
        else:
            value = self._key(secret)
            if not value:
                raise DriveError(f"no {secret} key stored on headset")
        return self._slot_for(data, value, slot)

    def luks_add(self, dev: DeviceInfo, auth: str, new: str, role: str, tag: str, label: str = "",
                 passphrase: str | None = None) -> int:
        if new not in ("headset", "recovery", "stdin") or role not in ("headset", "recovery", "extra"):
            raise DriveError("invalid key arguments")
        if not _TAG_RE.match(tag or "") or (label and not _LABEL_RE.match(label)):
            raise DriveError("invalid key tag or label")
        d = self._dir(dev)
        data = self._luks(d)
        if data.get("reencrypt"):
            raise DriveError(f"{dev.dev_path} is being encrypted or re-keyed; try again when that has finished")
        if self._slot_for(data, self._key(auth)) is None:
            raise DriveError(f"the {auth} key does not open {dev.dev_path}")
        if new == "stdin":
            if not _PASS_RE.match(passphrase or ""):
                raise DriveError("the passphrase does not have the expected format")
            value = passphrase
        else:
            value = self._key(new)
            if not value:
                raise DriveError(f"no {new} key stored")
        slot = self._add_slot(data, value)
        self._token_set(data, slot, role, tag, label)
        self._save_luks(d, data)
        self._header_backup(d)
        return slot

    def luks_kill(self, dev: DeviceInfo, slot: int) -> None:
        d = self._dir(dev)
        data = self._luks(d)
        if str(slot) not in data["slots"]:
            raise DriveError(f"{dev.dev_path} has no key slot {slot}")
        if data.get("reencrypt"):
            raise DriveError(f"{dev.dev_path} is being encrypted or re-keyed; try again when that has finished")
        rest = {k: v for k, v in data["slots"].items() if k != str(slot)}
        safe = any(self._key(w) and _h(self._key(w)) in rest.values() for w in ("headset", "recovery"))
        if not safe:
            raise DriveError(f"refused: after removing slot {slot} neither headset's key nor the "
                             f"recovery passphrase would open {dev.dev_path}")
        data["slots"] = rest
        data["tokens"] = {t: v for t, v in data["tokens"].items() if v.get("keyslots") not in ([str(slot)], [])}
        self._save_luks(d, data)
        self._header_backup(d)

    def luks_retag(self, dev: DeviceInfo, slot: int, role: str, tag: str, label: str = "") -> None:
        if role not in ("headset", "recovery", "extra") or not _TAG_RE.match(tag or "") \
                or (label and not _LABEL_RE.match(label)):
            raise DriveError("invalid key tag or label")
        d = self._dir(dev)
        data = self._luks(d)
        if str(slot) not in data["slots"]:
            raise DriveError(f"{dev.dev_path} has no key slot {slot}")
        self._token_set(data, slot, role, tag, label)
        self._save_luks(d, data)

    def header_backup(self, dev: DeviceInfo) -> str:
        d = self._dir(dev)
        self._luks(d)
        return self._header_backup(d)

    @staticmethod
    def _check_cancel(cancel) -> None:
        # Like the helper: a cancel stops before the work has finished; it stays pending.
        if cancel is not None and cancel():
            raise DriveError("cancelled; it resumes when started again")

    PROGRESS_FILE = "crypt_progress.json"

    def _progress_half_way(self, d: str, dev: DeviceInfo) -> None:
        """Like cryptsetup --progress-json half way through (read by crypt_progress)."""
        size = self._capacity(d)
        line = json.dumps({"device": dev.dev_path, "device_bytes": str(size // 2), "device_size": str(size),
                           "speed": "100000000", "eta_ms": str(size // 2 // 100000), "time_ms": "1000"})
        _write(os.path.join(d, self.PROGRESS_FILE), line + "\n")

    def _progress_done(self, d: str) -> None:
        try:
            os.remove(os.path.join(d, self.PROGRESS_FILE))
        except FileNotFoundError:
            pass

    def crypt_progress(self, dev: DeviceInfo) -> dict | None:
        try:
            return parse_crypt_progress(_read(os.path.join(self._dir(dev), self.PROGRESS_FILE)) or "")
        except (DriveError, OSError):
            return None

    def encrypt(self, dev: DeviceInfo, cancel=None) -> str:
        d = self._dir(dev)
        self._check_unmounted(d, dev)
        if not self._key("headset"):
            raise DriveError("no headset key stored (keystore-init)")
        if not self._key("recovery"):
            raise DriveError("set a recovery passphrase first: a drive must never depend on headset's key alone")
        fstype = (_read(os.path.join(d, "fstype")) or "").lower()
        if fstype == LUKS_TYPE.lower():
            data = self._luks(d)
            if not data.get("reencrypt"):
                self._ensure_headset(data, dev.dev_path)
                self._ensure_recovery(data)
                self._save_luks(d, data)
                self._header_backup(d)
                return "already encrypted"
            if not self._opens_with_headset(data):
                raise DriveError(f"neither headset's key nor the previous one opens {dev.dev_path} to resume its encryption")
            if self._interrupted(d):
                raise DriveError("encrypting stopped half way (simulated); run it again to resume")
        else:
            if fstype != "ext4" or not (_read(os.path.join(d, "label")) or "").startswith("321B-"):
                raise DriveError(f"{dev.dev_path} is not a 321B ext4 filesystem")
            hs = self._key("headset")
            data = {"slots": {"0": _h(hs)}, "tokens": {}, "reencrypt": {"op": "encrypt"},
                    "master": secrets.token_hex(8)}
            self._save_luks(d, data)
            _write(os.path.join(d, "fstype"), LUKS_TYPE)
            if self._interrupted(d):
                raise DriveError("encrypting stopped half way (simulated); run it again to resume")
        self._progress_half_way(d, dev)
        self._check_cancel(cancel)
        self._progress_done(d)
        data = self._luks(d)
        data["reencrypt"] = None
        self._save_luks(d, data)              # the encryption itself has finished
        self._ensure_headset(data, dev.dev_path)
        self._ensure_recovery(data)
        self._save_luks(d, data)
        self._header_backup(d)
        return "encrypted"

    def reencrypt(self, dev: DeviceInfo, slot: int, cancel=None) -> str:
        d = self._dir(dev)
        self._check_unmounted(d, dev)
        if not self._key("headset") or not self._key("recovery"):
            raise DriveError("both the headset key and a recovery passphrase must be stored")
        data = self._luks(d)
        if not data.get("reencrypt"):
            if self._slot_for(data, self._key("headset"), slot) != slot:
                raise DriveError(f"headset's key does not open slot {slot} of {dev.dev_path}")
            keep = {t: v for t, v in data["tokens"].items() if v.get("keyslots") == [str(slot)]}
            data["slots"] = {"0": data["slots"][str(slot)]}
            data["tokens"] = {t: {**v, "keyslots": ["0"]} for t, v in keep.items()}
            data["reencrypt"] = {"op": "reencrypt"}
            data["master"] = secrets.token_hex(8)
            self._save_luks(d, data)
        elif not self._opens_with_headset(data):
            raise DriveError(f"neither headset's key nor the previous one opens {dev.dev_path} to resume its re-key")
        if self._interrupted(d):
            raise DriveError("re-keying stopped half way (simulated); run it again to resume")
        self._progress_half_way(d, dev)
        self._check_cancel(cancel)
        self._progress_done(d)
        data = self._luks(d)
        data["reencrypt"] = None
        self._save_luks(d, data)              # the re-key itself has finished
        self._ensure_headset(data, dev.dev_path)
        self._ensure_recovery(data)
        self._save_luks(d, data)
        self._header_backup(d)
        return "re-keyed"

    def crypto_erase(self, dev: DeviceInfo, uuid_: str) -> str:
        d = self._dir(dev)
        self._check_unmounted(d, dev)
        self._luks(d)
        have = _read(os.path.join(d, "fs_uuid")) or ""
        if uuid_ != have:
            raise DriveError(f"confirmation {uuid_!r} is not the UUID of {dev.dev_path}")
        shutil.rmtree(os.path.join(d, FS_DIR), ignore_errors=True)
        for f in ("label", "fstype", "fs_uuid", LUKS_FILE):
            try:
                os.remove(os.path.join(d, f))
            except FileNotFoundError:
                pass
        try:
            os.remove(os.path.join(self._keys, "headers", have + ".img"))
        except FileNotFoundError:
            pass
        return "erased"

    def statvfs(self, mount_path: str) -> tuple[int, int]:
        mp = os.path.abspath(mount_path)
        d = os.path.dirname(mp)
        if os.path.basename(mp) != FS_DIR or os.path.dirname(d) != self.root:
            return super().statvfs(mount_path)
        cap = self._capacity(d)
        return cap, max(0, cap - _tree_bytes(mp))
