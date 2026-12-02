"""
File integrity primitives: SHA-256 hashing, SHA256SUMS files, directory
verification and durable copying.

Every night folder (on headset and on each SSD) is described by a
``SHA256SUMS`` file in the format written by GNU ``sha256sum``::

    <64 lowercase hex>  <file name>\\n

Night folders are flat (no sub-directories), so names never contain ``/``;
``read_sums`` rejects any entry that tries to escape the folder.

All functions are pure filesystem code (no Flask app or DB needed), stream in
4 MiB chunks so multi-GB dumps never sit in RAM, and accept optional
``cancel_cb()`` (called between chunks; it should raise to abort, e.g.
``JobContext.check_cancel``) and ``progress_cb(bytes_done)`` callbacks.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from typing import Callable, Iterable

CHUNK = 4 * 1024 * 1024
SUMS_NAME = "SHA256SUMS"
MANIFEST_NAME = "manifest.json"

# Files that describe a night folder rather than belong to it.
_META_NAMES = {SUMS_NAME, MANIFEST_NAME}

_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
# "<hex><space><space|*><name>"  — the second char is sha256sum's text/binary mode marker.
_LINE_RE = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")

class UnreadableError(OSError):
    """A file could not be read at all (I/O error, device gone). This says nothing about
    whether the data is intact, so callers that judge a copy must not call it corrupt."""


CancelCb = Callable[[], None] | None
ProgressCb = Callable[[int], None] | None


def _is_meta(name: str) -> bool:
    return name in _META_NAMES or name.startswith(".")


def _safe_name(name: str) -> bool:
    return bool(name) and "/" not in name and "\\" not in name and "\x00" not in name \
        and name not in (".", "..") and ".." not in name.split("/")


# ── Hashing / copying ────────────────────────────────────────────────────

def sha256_file(path: str, cancel_cb: CancelCb = None, progress_cb: ProgressCb = None) -> str:
    """Return the lowercase hex SHA-256 of ``path``, reading CHUNK bytes at a time."""
    h = hashlib.sha256()
    done = 0
    with open(path, "rb", buffering=0) as f:
        while True:
            if cancel_cb:
                cancel_cb()
            buf = f.read(CHUNK)
            if not buf:
                break
            h.update(buf)
            done += len(buf)
            if progress_cb:
                progress_cb(done)
    return h.hexdigest()


def fsync_dir(path: str) -> None:
    """fsync a directory so newly created/renamed entries in it are durable."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def copy_file(src: str, dst: str, cancel_cb: CancelCb = None, progress_cb: ProgressCb = None) -> str:
    """Copy ``src`` → ``dst`` in CHUNK pieces, fsync ``dst``, and return the SHA-256 of the
    bytes read from ``src`` (i.e. what was written). ``dst`` is overwritten if it exists.
    On any error (including cancellation) the partially written ``dst`` is removed.
    The containing directory is NOT fsync'd — call ``fsync_dir`` once after a batch."""
    h = hashlib.sha256()
    done = 0
    try:
        with open(src, "rb", buffering=0) as fin, open(dst, "wb", buffering=0) as fout:
            while True:
                if cancel_cb:
                    cancel_cb()
                buf = fin.read(CHUNK)
                if not buf:
                    break
                h.update(buf)
                view = memoryview(buf)
                while view:
                    n = fout.write(view)
                    view = view[n:]
                done += len(buf)
                if progress_cb:
                    progress_cb(done)
            fout.flush()
            os.fsync(fout.fileno())
    except BaseException:
        try:
            os.unlink(dst)
        except OSError:
            pass
        raise
    try:
        st = os.stat(src)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        pass
    return h.hexdigest()


# ── SHA256SUMS ───────────────────────────────────────────────────────────

def list_data_files(dir_path: str) -> list[str]:
    """Sorted names of top-level regular files that belong to the night (excludes
    SHA256SUMS, manifest.json and dotfiles; symlinks are not followed)."""
    names = []
    with os.scandir(dir_path) as it:
        for e in it:
            if e.is_file(follow_symlinks=False) and not _is_meta(e.name):
                names.append(e.name)
    return sorted(names)


def format_sums(sums: dict[str, str]) -> str:
    """Render a name→hex map as SHA256SUMS text (sorted by name)."""
    lines = []
    for name in sorted(sums):
        if not _safe_name(name):
            raise ValueError(f"unsafe file name in sums: {name!r}")
        hexd = sums[name]
        if not _HEX_RE.match(hexd or ""):
            raise ValueError(f"invalid sha256 for {name!r}")
        lines.append(f"{hexd.lower()}  {name}\n")
    return "".join(lines)


def write_sums_file(dir_path: str, sums: dict[str, str]) -> None:
    """Atomically write SHA256SUMS from an already-known map (tmp file + fsync + os.replace + dir fsync)."""
    data = format_sums(sums).encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".SHA256SUMS.", suffix=".tmp", dir=dir_path)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(dir_path, SUMS_NAME))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(dir_path)


def write_sums(dir_path: str, names: list[str] | None = None, cancel_cb: CancelCb = None,
               progress_cb: ProgressCb = None) -> dict[str, str]:
    """Hash ``names`` (default: every data file in ``dir_path``) and write SHA256SUMS.
    ``progress_cb`` receives cumulative bytes over all files. Returns name→hex."""
    if names is None:
        names = list_data_files(dir_path)
    sums: dict[str, str] = {}
    base = 0
    for name in sorted(names):
        if not _safe_name(name):
            raise ValueError(f"unsafe file name: {name!r}")
        path = os.path.join(dir_path, name)
        cb = (lambda n, b=base: progress_cb(b + n)) if progress_cb else None
        sums[name] = sha256_file(path, cancel_cb=cancel_cb, progress_cb=cb)
        base += os.path.getsize(path)
    write_sums_file(dir_path, sums)
    return sums


def parse_sums(text: str) -> dict[str, str]:
    """Parse SHA256SUMS text. Accepts CRLF and the ``*`` binary marker; blank lines and
    ``#`` comments are ignored. Raises ValueError on malformed lines, unsafe names or duplicates."""
    out: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _LINE_RE.match(line)
        if not m:
            raise ValueError(f"SHA256SUMS line {lineno} is malformed")
        hexd, name = m.group(1).lower(), m.group(2)
        if name.startswith("./"):
            name = name[2:]
        if not _safe_name(name):
            raise ValueError(f"SHA256SUMS line {lineno}: unsafe file name {name!r}")
        if name in out:
            raise ValueError(f"SHA256SUMS line {lineno}: duplicate entry for {name!r}")
        out[name] = hexd
    return out


def read_sums(dir_path: str) -> dict[str, str] | None:
    """Read ``dir_path/SHA256SUMS``. None if absent; ValueError if malformed."""
    path = os.path.join(dir_path, SUMS_NAME)
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("SHA256SUMS is not valid UTF-8") from exc
    return parse_sums(text)


# ── Verification ─────────────────────────────────────────────────────────

def verify_dir(dir_path: str, expected: dict[str, str], cancel_cb: CancelCb = None,
               sizes: dict[str, int] | None = None, progress_cb: ProgressCb = None,
               raise_unreadable: bool = False) -> list[str]:
    """Compare the folder's data files with ``expected`` (name→hex).

    Returns human-readable problems ([] = intact):
      * ``missing: <name>``        expected but not a regular file
      * ``extra: <name>``          present but not expected (SHA256SUMS, manifest.json, dotfiles ignored)
      * ``size mismatch: <name> (<actual> != <expected>)``  only when ``sizes`` is given (cheap pre-check;
        the file is then not hashed)
      * ``hash mismatch: <name>``
      * ``unreadable: <name>: <error>``  (or UnreadableError with ``raise_unreadable``:
        scrubs and restores use that, because an I/O error is not proof of corruption)
    ``progress_cb`` receives cumulative bytes hashed."""
    problems: list[str] = []
    if not os.path.isdir(dir_path):
        return [f"missing directory: {dir_path}"]
    try:
        present = set(list_data_files(dir_path))
    except OSError as exc:
        if raise_unreadable:
            raise UnreadableError(exc.errno, f"cannot list {dir_path}: {exc.strerror or exc}") from exc
        return [f"unreadable directory: {exc.strerror or exc}"]
    for name in sorted(present - set(expected)):
        problems.append(f"extra: {name}")
    base = 0
    for name in sorted(expected):
        if not _safe_name(name):
            problems.append(f"unsafe name in sums: {name!r}")
            continue
        if name not in present:
            problems.append(f"missing: {name}")
            continue
        path = os.path.join(dir_path, name)
        try:
            actual_size = os.path.getsize(path)
            if sizes is not None and name in sizes and int(sizes[name]) != actual_size:
                problems.append(f"size mismatch: {name} ({actual_size} != {int(sizes[name])})")
                continue
            cb = (lambda n, b=base: progress_cb(b + n)) if progress_cb else None
            actual = sha256_file(path, cancel_cb=cancel_cb, progress_cb=cb)
        except OSError as exc:
            if raise_unreadable:
                raise UnreadableError(exc.errno, f"cannot read {name}: {exc.strerror or exc}") from exc
            problems.append(f"unreadable: {name}: {exc.strerror or exc}")
            continue
        base += actual_size
        if actual != (expected[name] or "").lower():
            problems.append(f"hash mismatch: {name}")
    return problems


def dir_size(dir_path: str) -> tuple[int, int]:
    """(total bytes, file count) of top-level regular files (symlinks and subdirs not counted)."""
    total = count = 0
    with os.scandir(dir_path) as it:
        for e in it:
            if e.is_file(follow_symlinks=False):
                total += e.stat(follow_symlinks=False).st_size
                count += 1
    return total, count


def file_sizes(dir_path: str, names: Iterable[str]) -> dict[str, int]:
    """name→size for the given top-level files (missing files are omitted)."""
    out = {}
    for n in names:
        try:
            out[n] = os.path.getsize(os.path.join(dir_path, n))
        except OSError:
            pass
    return out
