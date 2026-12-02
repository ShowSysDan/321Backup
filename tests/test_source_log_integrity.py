"""Refresh-log parsing and integrity primitives (pure / filesystem only)."""
import pathlib
import gzip
import hashlib
import os

import pytest

from app.services import integrity
from app.services.source import parse_refresh_log, parse_refresh_log_text

ROOT = "/home/pgbackups"


def run(d, *body, start_ts="02:00:01"):
    return [f"{d} {start_ts} === refresh start -> {ROOT}/{d}"] + [f"{d} {b}" for b in body]


# ── refresh log ──────────────────────────────────────────────────────────

def test_done_failed_running():
    lines = (run("2026-09-27", "02:00:02 dumping ProductionDatabase", "02:31:07 === refresh done")
             + run("2026-09-28", "02:00:02 dumping ProductionDatabase",
                   "02:14:40 ERROR: refresh aborted with exit 1 at line 40", "02:14:41 === refresh done")
             + run("2026-09-29", "02:00:02 dumping ProductionDatabase"))
    assert parse_refresh_log_text("\n".join(lines)) == {
        "2026-09-27": "done", "2026-09-28": "failed", "2026-09-29": "running"}


def test_error_without_done_and_interrupted_run():
    lines = (run("2026-09-27", "02:14:40 ERROR: refresh aborted with exit 1 at line 40")
             + run("2026-09-28", "02:00:02 dumping wikijs")       # never finished, next run starts
             + run("2026-09-29", "02:30:00 === refresh done"))
    assert parse_refresh_log_text("\n".join(lines)) == {
        "2026-09-27": "failed", "2026-09-28": "failed", "2026-09-29": "done"}


def test_rerun_same_day_last_wins():
    failed_then_ok = (run("2026-09-29", "02:14:40 ERROR: refresh aborted with exit 1 at line 40",
                          "02:14:41 === refresh done")
                      + run("2026-09-29", "09:15:00 === refresh done", start_ts="09:00:00"))
    assert parse_refresh_log_text("\n".join(failed_then_ok)) == {"2026-09-29": "done"}
    ok_then_failed = (run("2026-09-29", "02:31:07 === refresh done")
                      + run("2026-09-29", "09:14:40 ERROR: disk full", start_ts="09:00:00"))
    assert parse_refresh_log_text("\n".join(ok_then_failed)) == {"2026-09-29": "failed"}
    ok_then_running = run("2026-09-29", "02:31:07 === refresh done") + run("2026-09-29", start_ts="09:00:00")
    assert parse_refresh_log_text("\n".join(ok_then_running)) == {"2026-09-29": "running"}


def test_noise_and_start_without_folder():
    text = "\n".join([
        "random line before anything",
        "2026-10-01 02:00:01 === refresh start",                 # no folder → date from timestamp
        "2026-10-01 02:00:05 some ERROR text that is not an error marker",
        "2026-10-01 02:31:07 === refresh done",
        "",
        "2026-10-02 02:00:01 === refresh start -> /home/pgbackups/2026-10-02/",
        "garbage ERROR: without timestamp",
        "2026-10-02 02:31:07 === refresh done",
    ])
    assert parse_refresh_log_text(text) == {"2026-10-01": "done", "2026-10-02": "done"}


def test_missing_and_gzip_log(tmp_path):
    assert parse_refresh_log(str(tmp_path / "nope.log")) == {}
    p = tmp_path / "pg-refresh.log.1"
    p.write_bytes(gzip.compress("\n".join(run("2026-09-01", "02:31:07 === refresh done")).encode()))
    assert parse_refresh_log(str(p)) == {"2026-09-01": "done"}
    empty = tmp_path / "empty.log"
    empty.write_text("")
    assert parse_refresh_log(str(empty)) == {}


def test_rotated_log_merged(app, tmp_path):
    from app.services.source import refresh_log_statuses
    log = app.config["REFRESH_LOG"]
    with open(log + ".1", "w") as fh:
        fh.write("\n".join(run("2026-09-01", "02:31:07 === refresh done")
                           + run("2026-09-02", "02:31:07 === refresh done")))
    with open(log, "w") as fh:
        fh.write("\n".join(run("2026-09-02", "02:10:00 ERROR: x", "02:11:00 === refresh done")
                           + run("2026-09-03")))
    assert refresh_log_statuses(app) == {"2026-09-01": "done", "2026-09-02": "failed", "2026-09-03": "running"}


# ── integrity ────────────────────────────────────────────────────────────

def make_dir(tmp_path, files: dict[str, bytes]):
    d = tmp_path / "night"
    d.mkdir()
    for name, data in files.items():
        (d / name).write_bytes(data)
    return str(d)


def test_sums_round_trip(tmp_path):
    files = {"globals.sql": b"CREATE ROLE x;\n", "ProductionDatabase.dump": os.urandom(9000), "empty.txt": b""}
    d = make_dir(tmp_path, files)
    (tmp_path / "night" / ".hidden").write_bytes(b"ignored")
    sums = integrity.write_sums(d)
    assert set(sums) == set(files)
    for n, data in files.items():
        assert sums[n] == hashlib.sha256(data).hexdigest()
    text = pathlib.Path(os.path.join(d, "SHA256SUMS")).read_text()
    assert text.splitlines()[0].endswith("  ProductionDatabase.dump")   # sorted, two spaces
    assert integrity.read_sums(d) == sums
    assert integrity.verify_dir(d, sums) == []
    assert integrity.verify_dir(d, sums, sizes={n: len(v) for n, v in files.items()}) == []
    assert integrity.dir_size(d) == (sum(map(len, files.values())) + len(text) + 7, 5)


def test_detects_mismatch_missing_extra(tmp_path):
    d = make_dir(tmp_path, {"a.dump": b"aaaa", "b.sql": b"bbbb"})
    sums = integrity.write_sums(d)
    with open(os.path.join(d, "a.dump"), "r+b") as fh:       # flip one byte, same size
        fh.write(b"X")
    os.remove(os.path.join(d, "b.sql"))
    pathlib.Path(os.path.join(d, "c.txt")).write_bytes(b"new")
    problems = integrity.verify_dir(d, sums)
    assert "hash mismatch: a.dump" in problems
    assert "missing: b.sql" in problems
    assert "extra: c.txt" in problems
    assert integrity.verify_dir(str(tmp_path / "gone"), sums)[0].startswith("missing directory")
    sz = integrity.verify_dir(d, {"a.dump": sums["a.dump"]}, sizes={"a.dump": 99})
    assert any(p.startswith("size mismatch: a.dump") for p in sz)


def test_copy_file(tmp_path):
    src = tmp_path / "src.bin"
    data = os.urandom(integrity.CHUNK + 123)
    src.write_bytes(data)
    seen = []
    digest = integrity.copy_file(str(src), str(tmp_path / "dst.bin"), progress_cb=seen.append)
    assert digest == hashlib.sha256(data).hexdigest()
    assert (tmp_path / "dst.bin").read_bytes() == data
    assert seen[-1] == len(data)

    class Stop(Exception):
        pass

    def cancel():
        raise Stop()
    with pytest.raises(Stop):
        integrity.copy_file(str(src), str(tmp_path / "dst2.bin"), cancel_cb=cancel)
    assert not (tmp_path / "dst2.bin").exists(), "a cancelled copy leaves nothing behind"


@pytest.mark.parametrize("text", [
    "nothex  file\n",
    "0" * 63 + "  short\n",
    "0" * 64 + " file-with-one-space-but-no-marker-and-no-name\n".replace(" file", "\tfile"),
    "0" * 64 + "  ../etc/passwd\n",
    "0" * 64 + "  sub/dir\n",
    "0" * 64 + "  a\n" + "1" * 64 + "  a\n",
])
def test_malformed_sums(text):
    with pytest.raises(ValueError):
        integrity.parse_sums(text)


def test_sums_accepts_binary_marker_crlf_comments(tmp_path):
    h = "ab" * 32
    assert integrity.parse_sums(f"# made by refresh\r\n{h.upper()} *x.dump\r\n\r\n{h}  ./y.sql\n") == {
        "x.dump": h, "y.sql": h}
    d = tmp_path / "n"
    d.mkdir()
    assert integrity.read_sums(str(d)) is None
    (d / "SHA256SUMS").write_bytes(b"\xff\xfe garbage")
    with pytest.raises(ValueError):
        integrity.read_sums(str(d))
