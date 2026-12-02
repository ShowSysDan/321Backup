"""Status readout over SSH (app/services/terminal.py, terminal_view.py).

render() is pure and tested at every size and bay state; the snapshot builder runs on
sim drives; and a real asyncssh client talks to the embedded server on a random port
(live view, keys, resize, exec/sftp/forwarding refused, the viewer limit, the host key
kept across restarts, a taken port)."""
from __future__ import annotations

import asyncio
import os
import re
import socket
import stat
import time
import warnings

import pytest

from conftest import apply_settings
from terminal_demo import demo_snapshot, drive_bay, other_bay

from app import db
from app.models import Event
from app.services import drive_manager, terminal
from app.services import terminal_view as tv

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    import asyncssh

ANY_ESC = re.compile(r"\x1b")
CSI_ANY = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def check_frame(lines, cols, rows):
    assert len(lines) == rows
    for ln in lines:
        vis = tv.visible(ln)
        assert len(vis) == cols, (len(vis), vis)
        assert "\x1b" not in vis
        assert all(ch.isprintable() for ch in vis), vis
        assert tv.sgr_codes(ln) <= tv.ALLOWED_SGR, tv.sgr_codes(ln) - tv.ALLOWED_SGR
        # Every escape in the output is one of our SGR sequences.
        assert len(ANY_ESC.findall(ln)) == len(tv._SGR_RE.findall(ln))
    return tv.unspread("\n".join(tv.visible(ln) for ln in lines))


# ── render(): sizes ──────────────────────────────────────────────────────

@pytest.mark.parametrize("cols,rows", [(120, 34), (160, 45), (200, 60), (300, 120)])
def test_full_layout_landscape(cols, rows):
    text = check_frame(tv.render(demo_snapshot(), cols, rows, log="big"), cols, rows)
    assert tv.layout_for(cols, rows, "big") == "full"
    head = text.splitlines()[0]
    assert "321Backup 0.3.0" in head and "headset" in head and "HEALTH DOWN" in head and "14:03:07" in head
    assert "Next copy Thu 03:30" in head and "Next verify Sun 23:00" in head
    for s in ("Bay 1", "Bay 2", "Bay 3", "Bay 4", "Blue-1", "Blue-2", "SAFE TO REMOVE", "DO NOT REMOVE",
              "TAKE THIS ONE", "copying 2026-12-02", "45%", "SMART OK", "SMART WARN", "blank SSD",
              "empty", "Alerts (2)", "Log (newest first)", "NIGHT_COPIED", "IDENTIFY"):
        assert s in text, s
    last = text.splitlines()[-1]
    assert last.startswith("q Quit  l Log: big  p Pause  w Wrap: off")
    assert "Offsite: Grey-3 (newest 11-23, 9 days)" in last
    # 2x2 grid: bays 1 and 2 share a row, bays 3 and 4 share a lower row; alerts on the right.
    lines = text.splitlines()
    r1 = next(i for i, ln in enumerate(lines) if "Bay 1" in ln)
    r3 = next(i for i, ln in enumerate(lines) if "Bay 3" in ln)
    assert "Bay 2" in lines[r1] and "Bay 4" in lines[r3] and r3 > r1 + 5
    assert lines[r1].index("Alerts") > lines[r1].index("Bay 2") > lines[r1].index("Bay 1")
    assert lines[r1].index("Alerts") >= cols * 3 // 5 - 1


def test_newest_events_first_and_wrap_toggle():
    snap = demo_snapshot()
    text = check_frame(tv.render(snap, 120, 34, log="big"), 120, 34)
    assert text.index("NIGHT_COPIED") < text.index("SMART_HOT") < text.index("SYNC_FAILED")
    assert "…" in text and "kept until a copy succeeds again" not in text
    wrapped = check_frame(tv.render(snap, 120, 34, wrap=True, log="big"), 120, 34)
    assert "w Wrap: on" in wrapped and "ProductionDatabase.dump" in wrapped and "SMART_HOT Blue-2:" in wrapped and "temperature is 63" in wrapped


def test_compact_layout_70x28():
    assert tv.layout_for(70, 28) == "compact"
    assert tv.layout_for(100, 15) == "compact"
    text = check_frame(tv.render(demo_snapshot(), 70, 28, log="big"), 70, 28)
    lines = text.splitlines()
    assert lines[1].startswith("1 Blue-1") and "SAFE TO REMOVE" in lines[1] and "TAKE" in lines[1]
    assert any(ln.startswith("2 Blue-2") and "DO NOT REMOVE" in ln and "45%" in ln for ln in lines)
    assert any(ln.startswith("4 empty") for ln in lines)
    assert "Log (newest first)" in text and "NIGHT_COPIED" in text
    assert "┌" not in text, "no boxes in the compact list"
    check_frame(tv.render(demo_snapshot(), 40, 10), 40, 10)
    check_frame(tv.render(demo_snapshot(), 80, 24), 80, 24)


@pytest.mark.parametrize("cols,rows", [(39, 30), (120, 9), (10, 3), (1, 1)])
def test_tiny_window(cols, rows):
    text = check_frame(tv.render(demo_snapshot(), cols, rows), cols, rows)
    if cols >= 22:
        assert "make the window bigger" in text
    assert "Blue-1" not in text


def test_screen_size_is_capped():
    lines = tv.render(demo_snapshot(), 5000, 5000)
    check_frame(lines, tv.MAX_COLS, tv.MAX_ROWS)


def test_paused_and_hold_in_header():
    snap = demo_snapshot()
    snap["hold"] = {"on": True, "reason": "recovery"}
    head = check_frame(tv.render(snap, 120, 34, paused=True), 120, 34).splitlines()[0]
    assert "PAUSED" in head and "REFRESH HOLD" in head and "14:03:07" in head
    assert "p Resume" in check_frame(tv.render(snap, 120, 34, paused=True), 120, 34)


def test_health_levels():
    for level, word in (("ok", "HEALTH OK"), ("warn", "HEALTH WARN"), ("down", "HEALTH DOWN")):
        snap = demo_snapshot()
        snap["health"]["level"] = level
        line = tv.render(snap, 120, 34)[0]
        assert word in tv.visible(line)
    snap["health"]["level"] = "down"
    assert "41" in tv.sgr_codes(tv.render(snap, 120, 34)[0]) or 41 in tv.sgr_codes(tv.render(snap, 120, 34)[0])


# ── render(): ASCII and sanitizing ───────────────────────────────────────

def test_ascii_fallback():
    for cols, rows in ((120, 34), (80, 24)):
        text = check_frame(tv.render(demo_snapshot(), cols, rows, unicode=False), cols, rows)
        assert text.isascii(), {ch for ch in text if not ch.isascii()}
    text = check_frame(tv.render(demo_snapshot(), 120, 34, unicode=False), 120, 34)
    assert "+-" in text and "|" in text and "SAFE TO REMOVE" in text and "63 C" in text


def test_wants_ascii():
    assert terminal.wants_ascii("dumb", {}) and terminal.wants_ascii("vt100", {})
    assert not terminal.wants_ascii("xterm-256color", {})
    assert not terminal.wants_ascii("xterm", {"LANG": "en_US.UTF-8"})
    assert terminal.wants_ascii("xterm", {"LANG": "C"})
    assert terminal.wants_ascii("xterm", {"LANG": "en_US.UTF-8", "LC_ALL": "POSIX"})
    assert not terminal.wants_ascii("xterm", {"LC_CTYPE": "de_DE.utf8"})
    assert terminal.wants_ascii("xterm", {}, username="ascii")
    assert terminal.wants_ascii("xterm", {}, forced=True)


EVIL = "\x1b[2J\x1b]0;owned\x07\x1bP+q\x1b\\\x9b31m‮Evil​\x00\x7f漢́\r\nX"


def test_control_char_injection_is_stripped():
    assert tv.clean(EVIL) == "[2J]0;ownedP+q\\31mEvil?  X"
    assert tv.clean("Blue-1 — 63 °C", ascii_only=True) == "Blue-1 - 63 C"
    snap = demo_snapshot()
    snap["hostname"] = EVIL
    snap["version"] = EVIL
    snap["bays"][0]["name"] = EVIL
    snap["bays"][0]["model"] = EVIL
    snap["bays"][0]["errors"] = [EVIL]
    snap["bays"][1]["state"] = EVIL
    snap["bays"][2]["claims"] = EVIL
    snap["alerts"].append({"level": "danger", "short": EVIL, "message": EVIL})
    snap["events"].insert(0, {"time": EVIL, "level": "ERROR", "code": EVIL, "message": EVIL})
    snap["offsite"][0]["name"] = EVIL
    snap["health"]["message"] = EVIL
    for cols, rows, uni in ((120, 34, True), (160, 45, True), (80, 24, True), (120, 34, False)):
        lines = tv.render(snap, cols, rows, unicode=uni, wrap=True)
        text = check_frame(lines, cols, rows)
        assert "Evil" in text
        raw = "".join(lines)
        assert "\x1b]" not in raw and "\x07" not in raw and "\x9b" not in raw and "‮" not in raw
        assert "\x1b[2J" not in raw and "漢" not in raw


def test_only_16_colors():
    snap = demo_snapshot()
    for cols, rows in ((120, 34), (160, 45), (80, 24), (30, 5)):
        for uni in (True, False):
            for ln in tv.render(snap, cols, rows, unicode=uni):
                assert "38;5" not in ln and "48;5" not in ln and "38;2" not in ln and "48;2" not in ln
                assert tv.sgr_codes(ln) <= tv.ALLOWED_SGR
    assert tv.render(snap, 120, 34, color=False)[0].isprintable()


# ── render(): every bay state ────────────────────────────────────────────

def _one(b):
    snap = demo_snapshot()
    b = dict(b, pos=1)
    snap["bays"][0] = b
    return snap


@pytest.mark.parametrize("bay,expect", [
    (drive_bay(1, "Blue-1"), ["Blue-1", "SAFE TO REMOVE", "State  idle", "Newest 2026-12-01  (14 nights)",
                              "Oldest 2026-11-18", "Space  ", "33%", "used 153", "free 265", "rsv 10%", "SMART OK · wear 1% · 30°C"]),
    (drive_bay(1, "Blue-1", safe=False, busy=True, state="copying 2026-12-02", state_kind="job", progress=7),
     ["DO NOT REMOVE", "copying 2026-12-02", "7%"]),
    (drive_bay(1, "Blue-1", safe=False, state="verifying (test restore)", state_kind="job", progress=50),
     ["verifying (test restore)", "50%"]),
    (drive_bay(1, "Blue-1", safe=False, state="scrubbing (re-verifying files)", state_kind="job", progress=0),
     ["scrubbing"]),
    (drive_bay(1, "Blue-1", safe=False, state="fsck (checking filesystem)", state_kind="job", progress=0), ["fsck"]),
    (drive_bay(1, "Blue-1", state="waiting: sync queued", state_kind="queued"), ["waiting: sync queued"]),
    (drive_bay(1, "Blue-1", identifying=True, identify_left=9), ["IDENTIFY: light blinking, 9s"]),
    (drive_bay(1, "Blue-1", smart={"verdict": "fail", "wear": 96, "temp": 41, "error": None}),
     ["SMART FAIL · wear 96%"]),
    (drive_bay(1, "Blue-1", smart=None), ["SMART not read yet"]),
    (drive_bay(1, "Blue-1", smart={"verdict": None, "wear": None, "temp": None, "error": "timeout"}),
     ["SMART unreadable"]),
    (drive_bay(1, "Blue-1", errors=["sync #12 failed: disk full"]), ["sync #12 failed: disk full"]),
    (drive_bay(1, "Blue-1", free_bytes=None), ["not measured yet"]),
    (drive_bay(1, "Blue-1", suggested=True), ["TAKE THIS ONE"]),
    (other_bay(1, "blank"), ["blank SSD — not initialized", "SAFE TO REMOVE"]),
    (other_bay(1, "foreign"), ["foreign disk — ignored"]),
    (other_bay(1, "conflict", claims="Blue-7", safe=True), ["IDENTITY CONFLICT", "claims to be Blue-7"]),
    (other_bay(1, "duplicate", claims="Blue-7"), ["DUPLICATE DRIVE"]),
    (other_bay(1, "adoptable", claims="Old-2"), ["unregistered 321Backup drive", "marker name Old-2"]),
    (other_bay(1, "unrecognized"), ["marker unreadable"]),
    (other_bay(1, "outside_dock"), ["not on the pinned dock"]),
    (other_bay(1, "blank", safe=False, mounted=True, state_kind="mounted"), ["DO NOT REMOVE"]),
    ({"kind": "empty", "bay": None}, ["Bay 1", "empty"]),
])
def test_bay_states(bay, expect):
    for cols, rows in ((120, 34), (160, 45)):
        text = check_frame(tv.render(_one(bay), cols, rows, log="big"), cols, rows)
        left = "\n".join(ln[: cols * 3 // 10] for ln in text.splitlines())
        for e in expect:
            assert e in left, (e, left)
    check_frame(tv.render(_one(bay), 80, 24), 80, 24)
    # 2x2 on a wall strip (wide, short boxes: badge left, details right): long lines wrap
    # instead of being cut, so every word still shows.
    for cols, rows in ((108, 28), (120, 30), (135, 36)):
        text = check_frame(tv.render(_one(bay), cols, rows), cols, rows)
        box = " ".join(ln[: cols // 2] for ln in text.splitlines()[1:-1])
        words = " ".join(box.replace("│", " ").split())
        for e in expect:
            if e in ("TAKE THIS ONE",):
                e = "TAKE"
            if e.startswith("Newest") or e.startswith("Free"):
                continue
            e = e.replace("rsv 10%", "")
            for w in e.split():
                assert w in words, (w, e, words)


def test_bay_border_colors():
    busy = tv.render(_one(drive_bay(1, "Blue-1", safe=False, busy=True)), 120, 34)
    assert {1, 31} <= tv.sgr_codes(busy[1][:40]), "red border while busy"
    safe = tv.render(_one(drive_bay(1, "Blue-1")), 120, 34)
    assert 34 in tv.sgr_codes(safe[1][:40]), "blue border: safe, not the one to take"
    take = tv.render(_one(drive_bay(1, "Blue-1", suggested=True)), 120, 34)
    assert 32 in tv.sgr_codes(take[1][:40]), "green border: the drive to take"


def test_take_badge_is_green_and_other_safe_drives_blue():
    for cols, rows in ((120, 30), (160, 45), (80, 24), (120, 34)):
        take = tv.render(_one(drive_bay(1, "Blue-1", suggested=True)), cols, rows)
        safe = tv.render(_one(drive_bay(1, "Blue-1")), cols, rows)
        ttxt = tv.unspread("\n".join(map(tv.visible, take)))
        assert "TAKE THIS ONE" in ttxt and "SAFE TO REMOVE" in ttxt
        tline = next(ln for ln in take if "TAKE THIS ONE" in tv.unspread(tv.visible(ln)) and "42" in ln)
        assert 42 in tv.sgr_codes(tline), "green badge for the drive to take"
        sline = next(ln for ln in safe if "SAFE TO REMOVE" in tv.unspread(tv.visible(ln)))
        assert 44 in tv.sgr_codes(sline) and 42 not in tv.sgr_codes(sline), "blue badge otherwise"
    # compact list: the take drive's SAFE TO REMOVE is green, the others blue
    lines = tv.render(_one(drive_bay(1, "Blue-1", suggested=True)), 60, 20)
    ln = next(x for x in lines if "SAFE TO REMOVE" in tv.unspread(tv.visible(x)))
    assert 42 in tv.sgr_codes(ln) and "TAKE" in tv.visible(ln)
    empty = tv.render(_one({"kind": "empty", "bay": None}), 120, 34)
    assert 90 in tv.sgr_codes(empty[1][:40])


def test_long_names_and_messages_are_truncated():
    snap = demo_snapshot()
    snap["bays"][0]["name"] = "X" * 400
    snap["bays"][0]["errors"] = ["E" * 1000]
    snap["alerts"] = [{"level": "warning", "short": "s", "message": "A" * 2000}] * 30
    snap["events"] = [{"time": "12-02 14:03", "level": "INFO", "code": "C" * 100, "message": "M" * 5000}] * 200
    snap["offsite"] = [{"name": f"Grey-{i}", "newest_night": "2026-11-23", "days": 9} for i in range(40)]
    for cols, rows in ((120, 34), (160, 45), (80, 24), (40, 10)):
        for wrap in (False, True):
            text = check_frame(tv.render(snap, cols, rows, wrap=wrap), cols, rows)
            assert "…" in text
    text = check_frame(tv.render(snap, 120, 34, log="big"), 120, 34)
    assert "more line(s)" in text
    assert "more alerts" in check_frame(tv.render(snap, 120, 30), 120, 30)


def test_extra_devices_listed_below_the_grid():
    snap = demo_snapshot()
    snap["extra"] = [other_bay(5, "foreign"), drive_bay(6, "Blue-6")]
    text = check_frame(tv.render(snap, 120, 34, log="big"), 120, 34)
    assert "Also connected (2):" in text and "5 foreign disk" in text and "6 Blue-6" in text
    text = check_frame(tv.render(snap, 120, 30), 120, 30)
    assert "Also connected (2):" in text and "5 foreign disk" in text and "6 Blue-6 (safe)" in text
    text = check_frame(tv.render(snap, 80, 24), 80, 24)
    assert "6 Blue-6" in text


def test_event_text_drops_the_field_prefix():
    assert tv.event_text("NIGHT_COPIED", "NIGHT_COPIED drive=Blue-1 night=2026-12-01 copied it") == "copied it"
    assert tv.event_text("X", 'X bay="usb 2-1" Blue-1 inserted') == "Blue-1 inserted"
    assert tv.event_text("SMART_READ", "SMART_READ drive=Blue-1 verdict=ok") == "drive=Blue-1 verdict=ok"
    assert tv.event_text("APP_START", "APP_START") == ""


def test_plain_text_snapshot():
    out = tv.plain_text(demo_snapshot())
    assert "\x1b" not in out and "Blue-1" in out and "SAFE TO REMOVE" in tv.unspread(out)
    assert all(len(ln) <= 120 for ln in out.splitlines())


# ── Snapshot builder (sim drives) ────────────────────────────────────────

def _dock(app, initialized_drive, sim_drive):
    d = initialized_drive("Blue-1")
    with open(os.path.join(app.config["SIM_DRIVE_ROOT"], d.serial, "bay"), "w") as fh:
        fh.write("usb 2-1.2")
    sim_drive("blank-1", bay="usb 2-1.1")
    sim_drive("foreign-1", label="DATA", fstype="ntfs", bay="usb 2-1.10")
    drive_manager.poll(app)
    db.session.expire_all()
    return d


def test_snapshot_with_sim_drives(app, initialized_drive, sim_drive):
    d = _dock(app, initialized_drive, sim_drive)
    snap = tv.build_snapshot(app)
    assert snap["version"] == app.config["APP_VERSION"] and snap["hostname"]
    kinds = [(b["pos"], b["kind"], b.get("bay")) for b in snap["bays"]]
    # Natural sort of the port names: 2-1.1, 2-1.2, 2-1.10; the fourth bay is empty.
    assert kinds == [(1, "blank", "usb 2-1.1"), (2, "drive", "usb 2-1.2"), (3, "foreign", "usb 2-1.10"),
                     (4, "empty", None)]
    blue = snap["bays"][1]
    assert blue["name"] == "Blue-1" and blue["safe"] and blue["state"] == "idle"
    assert blue["smart"] is None or "verdict" in blue["smart"]
    assert snap["health"]["level"] in ("ok", "warn", "down")
    assert any(e["code"] == "DRIVE_INITIALIZED" for e in snap["events"])
    assert snap["take"]["name"] in (None, "Blue-1")
    text = check_frame(tv.render(snap, 120, 34), 120, 34)
    assert "Blue-1" in text and "blank SSD" in text and "foreign disk" in text
    # The drive leaves: it is listed as offsite.
    os.rename(os.path.join(app.config["SIM_DRIVE_ROOT"], d.serial),
              os.path.join(app.config["SIM_DRIVE_ROOT"], "." + d.serial))
    drive_manager.poll(app)
    db.session.expire_all()
    snap = tv.build_snapshot(app)
    assert [o["name"] for o in snap["offsite"]] == ["Blue-1"]
    assert snap["bays"][1]["kind"] == "empty" and snap["bays"][1]["bay"] == "usb 2-1.2", \
        "the bay a registered drive was last seen in keeps its position"


def test_snapshot_shows_a_running_sync(app, initialized_drive, sim_drive):
    from app.models import JobLog
    from app.services import jobs
    d = _dock(app, initialized_drive, sim_drive)
    job = jobs.submit("sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id})
    job.status, job.progress = "running", 42
    db.session.add(JobLog(job_id=job.id, level="INFO", message="copying 2026-12-01: 4 file(s), 3.0 GiB"))
    db.session.commit()
    snap = tv.build_snapshot(app)
    blue = next(b for b in snap["bays"] if b.get("name") == "Blue-1")
    assert blue["state"] == "copying 2026-12-01" and blue["progress"] == 42 and not blue["safe"]
    text = check_frame(tv.render(snap, 120, 34), 120, 34)
    assert "DO NOT REMOVE" in text and "42%" in text


def test_snapshot_never_raises(app, monkeypatch):
    from app.services import take
    monkeypatch.setattr(take, "suggest", lambda a: 1 / 0)
    snap = tv.build_snapshot(app)
    assert "take" in snap["errors"]
    check_frame(tv.render(snap, 120, 34), 120, 34)
    err = tv.error_snapshot("boom")
    assert "boom" in check_frame(tv.render(err, 120, 34), 120, 34)


# ── The SSH server ───────────────────────────────────────────────────────

@pytest.fixture
def ssh_server(app, tmp_path):
    servers = []

    def make(**kw):
        opts = dict(bind="127.0.0.1", port=0, host_key_path=str(tmp_path / "data" / "ssh_host_key"),
                    max_sessions=8)
        opts.update(kw)
        srv = terminal.StatusServer(app, **opts)
        servers.append(srv)
        assert srv.start(), srv.error
        return srv

    yield make
    for srv in servers:
        srv.stop()
        assert not srv.thread.is_alive()


async def _connect(port, username="status"):
    return await asyncssh.connect("127.0.0.1", port, username=username, known_hosts=None,
                                  client_keys=[], agent_path=None, password=None)


async def _read_until(stream, needle: str, timeout: float = 15.0) -> str:
    buf = ""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while needle not in CSI_ANY.sub("", buf):
        left = end - loop.time()
        if left <= 0:
            raise AssertionError(f"{needle!r} not seen in {CSI_ANY.sub('', buf)[-2000:]!r}")
        try:
            chunk = await asyncio.wait_for(stream.read(65536), timeout=left)
        except asyncio.TimeoutError:
            continue
        if not chunk:
            raise AssertionError(f"stream ended before {needle!r}: {CSI_ANY.sub('', buf)[-2000:]!r}")
        buf += chunk
    return buf


def _run(coro):
    return asyncio.run(coro)


def _wait_for(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


def test_live_view_over_ssh(app, initialized_drive, sim_drive, ssh_server):
    _dock(app, initialized_drive, sim_drive)
    apply_settings(app, {"TERMINAL_REFRESH_SECONDS": "1"})
    srv = ssh_server()

    async def go():
        async with await _connect(srv.port) as conn:
            proc = await conn.create_process(term_type="xterm-256color", term_size=(120, 34))
            first = await _read_until(proc.stdout, " Log: ")
            assert first.startswith(terminal.ENTER), "alternate screen, hidden cursor, no autowrap"
            plain = tv.unspread(CSI_ANY.sub("", first))
            assert "SAFE TO REMOVE" in plain
            assert "Blue-1" in plain and "Bay 1" in plain and "blank SSD" in plain and "HEALTH" in plain
            assert "38;5" not in first and "38;2" not in first
            # Resize: compact list, then "make the window bigger".
            proc.change_terminal_size(80, 24)
            await _read_until(proc.stdout, " Log: ")
            proc.change_terminal_size(30, 8)
            await _read_until(proc.stdout, "make the window bigger")
            proc.change_terminal_size(120, 34)
            await _read_until(proc.stdout, "Log: small")
            proc.stdin.write("l")                        # small -> off
            await _read_until(proc.stdout, "Log: off")
            proc.stdin.write("l")                        # off -> big: the alerts + log column
            await _read_until(proc.stdout, "Alerts")
            proc.stdin.write("w")
            await _read_until(proc.stdout, "Wrap: on")
            proc.stdin.write("p")
            await _read_until(proc.stdout, "PAUSED")
            proc.stdin.write("p")
            await _read_until(proc.stdout, "Pause")
            proc.stdin.write("xyz\x1b[A")                 # ignored
            proc.stdin.write("q")
            rest = await _read_until(proc.stdout, "Disconnected from the 321Backup status readout")
            assert terminal.LEAVE in rest
            await asyncio.wait_for(proc.wait_closed(), 10)
        assert len(srv.sessions) == 0

    _run(go())
    assert _wait_for(lambda: Event.query.filter_by(code="TERMINAL_DISCONNECT").count() == 1)
    db.session.expire_all()
    ev = Event.query.filter_by(code="TERMINAL_CONNECT").one()
    assert ev.level == "INFO" and "127.0.0.1" in ev.message and "120x34" in ev.message


def test_only_changed_lines_are_sent(app, ssh_server):
    apply_settings(app, {"TERMINAL_REFRESH_SECONDS": "1"})
    srv = ssh_server()

    async def go():
        async with await _connect(srv.port) as conn:
            proc = await conn.create_process(term_type="xterm", term_size=(120, 34))
            first = await _read_until(proc.stdout, " Log: ")
            await asyncio.sleep(2.5)                   # two refreshes: only the clock line changes
            more = ""
            try:
                more = await asyncio.wait_for(proc.stdout.read(65536), 1)
            except asyncio.TimeoutError:
                pass
            assert len(more) < len(first) / 4
            assert "\x1b[2J" not in more
            proc.stdin.write("q")
            await _read_until(proc.stdout, "Disconnected")

    _run(go())


def test_connect_events_are_rate_limited(app, ssh_server):
    srv = ssh_server()

    async def go():
        for _ in range(3):
            async with await _connect(srv.port) as conn:
                proc = await conn.create_process(term_type="xterm", term_size=(120, 34))
                await _read_until(proc.stdout, " Log: ")
                proc.stdin.write("q")
                await _read_until(proc.stdout, "Disconnected")
                await asyncio.wait_for(proc.wait_closed(), 10)

    _run(go())
    assert _wait_for(lambda: Event.query.filter_by(code="TERMINAL_DISCONNECT").count() >= 1)
    time.sleep(0.3)
    db.session.expire_all()
    assert Event.query.filter_by(code="TERMINAL_CONNECT").count() == 1
    assert Event.query.filter_by(code="TERMINAL_DISCONNECT").count() == 1


def test_ascii_user_and_dumb_terminal(app, ssh_server):
    srv = ssh_server()

    async def go():
        for user, term in (("ascii", "xterm"), ("status", "vt100")):
            async with await _connect(srv.port, username=user) as conn:
                proc = await conn.create_process(term_type=term, term_size=(120, 34))
                out = await _read_until(proc.stdout, " Log: ")
                assert "┌" not in out and "+-" in out
                proc.stdin.write("q")
                await _read_until(proc.stdout, "Disconnected")

    _run(go())


def test_exec_and_no_pty_get_a_snapshot_only(app, ssh_server):
    srv = ssh_server()

    async def go():
        async with await _connect(srv.port) as conn:
            r = await asyncio.wait_for(conn.run("rm -rf / ; id", check=False), 15)
            assert r.exit_status == 0
            assert "commands are not run" in r.stdout and "Bay 1" in r.stdout and "\x1b" not in r.stdout
            r = await asyncio.wait_for(conn.run(check=False, term_type=None), 15)   # ssh -T: shell, no PTY
            assert "Bay 1" in r.stdout and "\x1b" not in r.stdout and "commands are not run" not in r.stdout

    _run(go())


def test_sftp_scp_and_forwarding_refused(app, ssh_server):
    srv = ssh_server()

    async def go():
        async with await _connect(srv.port) as conn:
            with pytest.raises((asyncssh.Error, OSError)):
                async with conn.start_sftp_client():
                    pass
            with pytest.raises(asyncssh.ChannelOpenError):
                await conn.open_connection("127.0.0.1", srv.port)       # ssh -L
            with pytest.raises(asyncssh.ChannelListenError):
                await conn.forward_remote_port("127.0.0.1", 0, "127.0.0.1", 22)   # ssh -R
            # Still usable afterwards: a normal view works on the same connection.
            proc = await conn.create_process(term_type="xterm", term_size=(120, 34))
            await _read_until(proc.stdout, " Log: ")
            proc.stdin.write("q")
            await _read_until(proc.stdout, "Disconnected")

    _run(go())


def test_max_sessions(app, ssh_server):
    srv = ssh_server(max_sessions=2)

    async def go():
        conns = [await _connect(srv.port) for _ in range(3)]
        try:
            procs = []
            for c in conns[:2]:
                p = await c.create_process(term_type="xterm", term_size=(120, 34))
                await _read_until(p.stdout, " Log: ")
                procs.append(p)
            extra = await conns[2].create_process(term_type="xterm", term_size=(120, 34))
            out = await _read_until(extra.stdout, "too many viewers")
            assert "(2)" in out
            await asyncio.wait_for(extra.wait_closed(), 10)
            assert extra.exit_status == 1
            # One leaves: the next viewer gets in.
            procs[0].stdin.write("q")
            await _read_until(procs[0].stdout, "Disconnected")
            await asyncio.wait_for(procs[0].wait_closed(), 10)
            p = await conns[2].create_process(term_type="xterm", term_size=(120, 34))
            await _read_until(p.stdout, " Log: ")
        finally:
            for c in conns:
                c.close()
                await c.wait_closed()

    _run(go())


def test_input_flood_disconnects(app, ssh_server):
    srv = ssh_server()

    async def go():
        async with await _connect(srv.port) as conn:
            proc = await conn.create_process(term_type="xterm", term_size=(120, 34))
            await _read_until(proc.stdout, " Log: ")
            proc.stdin.write("x" * 20000)
            await _read_until(proc.stdout, "Too much input")
            await asyncio.wait_for(proc.wait_closed(), 10)

    _run(go())


def test_host_key_created_once_and_reused(app, ssh_server, tmp_path):
    path = tmp_path / "data" / "ssh_host_key"

    async def fingerprint(port):
        async with await _connect(port) as conn:
            return conn.get_server_host_key().get_fingerprint("sha256")

    a = ssh_server()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert b"OPENSSH PRIVATE KEY" in path.read_bytes()
    fp1 = _run(fingerprint(a.port))
    assert fp1 == a.fingerprint
    a.stop()
    os.chmod(path, 0o644)
    b = ssh_server()
    assert _run(fingerprint(b.port)) == fp1
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, "permissions repaired"


def test_port_in_use_is_logged_and_the_app_keeps_running(app, tmp_path, caplog):
    blocker = socket.socket()
    try:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        srv = terminal.StatusServer(app, bind="127.0.0.1", port=port,
                                    host_key_path=str(tmp_path / "k"))
        with caplog.at_level("ERROR"):
            assert srv.start() is False
        srv.thread.join(10)
        assert not srv.thread.is_alive()
        assert "cannot listen on 127.0.0.1:%d" % port in srv.error
        assert "status readout over SSH is OFF" in caplog.text
        ev = Event.query.filter_by(code="TERMINAL_LISTEN_FAILED").one()
        assert ev.level == "ERROR"
    finally:
        blocker.close()
    assert app.test_client().get("/api/status").status_code == 200


def test_create_app_starts_and_survives_a_taken_port(monkeypatch, tmp_path, paths):
    """create_app with background threads on: the readout starts from there, and a taken
    port does not stop the app."""
    import sys
    from app import create_app
    # The config map create_app uses (another test may have reloaded the config module).
    TestConfig = sys.modules["app"].config["testing"]
    from app.services import jobs, scheduler, watchdog
    monkeypatch.setattr(TestConfig, "START_BACKGROUND", True)
    monkeypatch.setattr(TestConfig, "TERMINAL_HOST_KEY", str(tmp_path / "data" / "ssh_host_key"))
    monkeypatch.setattr(jobs, "init_runner", lambda a: None)
    monkeypatch.setattr(scheduler, "init_scheduler", lambda a: None)
    monkeypatch.setattr(watchdog, "start", lambda a: None)
    monkeypatch.setenv("TERMINAL_BIND", "127.0.0.1")
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    try:
        monkeypatch.setenv("TERMINAL_SSH_PORT", str(port))
        application = create_app("testing")
        try:
            srv = terminal.server()
            assert srv is not None and not srv.running and "cannot listen" in srv.error
            with application.app_context():
                assert Event.query.filter_by(code="TERMINAL_LISTEN_FAILED").count() == 1
        finally:
            terminal.stop()
            with application.app_context():
                db.drop_all()
                db.engine.dispose()
        blocker.close()
        monkeypatch.setenv("TERMINAL_SSH_PORT", str(port))
        application = create_app("testing")
        try:
            srv = terminal.server()
            assert srv is not None and srv.running and srv.port == port
            assert application.config["TERMINAL_SSH_PORT"] == port
        finally:
            terminal.stop()
            with application.app_context():
                db.drop_all()
                db.engine.dispose()
        monkeypatch.setenv("TERMINAL_SSH_PORT", "0")
        application = create_app("testing")
        try:
            assert terminal.server() is None
        finally:
            with application.app_context():
                db.drop_all()
                db.engine.dispose()
    finally:
        blocker.close()
        terminal.stop()


def test_settings_are_env_only_and_validated(app, client):
    from app.services.settings_service import LOCKED_KEYS, SCHEMA_MAP, validate
    for k in ("TERMINAL_SSH_PORT", "TERMINAL_BIND", "TERMINAL_MAX_SESSIONS"):
        assert k in LOCKED_KEYS
    assert SCHEMA_MAP["TERMINAL_SSH_PORT"]["default"] == "5322"
    assert not SCHEMA_MAP["TERMINAL_REFRESH_SECONDS"].get("locked")
    assert validate("TERMINAL_BIND", "0.0.0.0")[0] and validate("TERMINAL_BIND", "::")[0]
    assert not validate("TERMINAL_BIND", "evil.example; rm")[0]
    assert not validate("TERMINAL_SSH_PORT", "70000")[0]
    r = client.put("/api/settings", json={"TERMINAL_SSH_PORT": "22"})
    assert r.status_code >= 400 and ".env" in r.get_data(as_text=True)
    assert app.config["TERMINAL_SSH_PORT"] == 5322


# ── Review fixes ─────────────────────────────────────────────────────────

def test_bay_numbers_come_from_the_port_or_lun():
    assert tv.bay_numbers(["usb 2-1.2", "usb 2-1.4"]) == {"usb 2-1.2": 2, "usb 2-1.4": 4}
    assert tv.bay_numbers(["usb 2-1", "usb 2-1 lun 2"]) == {"usb 2-1": 1, "usb 2-1 lun 2": 3}
    assert tv.bay_numbers(["usb 2-1.1", "usb 2-1.10"]) is None          # not 1-4
    assert tv.bay_numbers(["usb 2-1.1", "usb 3-1.2"]) is None           # two hubs
    assert tv.bay_numbers(["bay-a"]) is None and tv.bay_numbers([]) is None


def test_bay_positions_stay_when_a_drive_leaves(app, initialized_drive, sim_drive):
    d = initialized_drive("Blue-1")
    with open(os.path.join(app.config["SIM_DRIVE_ROOT"], d.serial, "bay"), "w") as fh:
        fh.write("usb 2-1.3")
    sim_drive("blank-1", bay="usb 2-1.1")
    drive_manager.poll(app)
    db.session.expire_all()
    pos = {b.get("name") or b["kind"]: b["pos"] for b in tv.build_snapshot(app)["bays"] if b["kind"] != "empty"}
    assert pos == {"blank": 1, "Blue-1": 3}
    os.rename(os.path.join(app.config["SIM_DRIVE_ROOT"], "blank-1"),
              os.path.join(app.config["SIM_DRIVE_ROOT"], ".blank-1"))
    drive_manager.poll(app)
    snap = tv.build_snapshot(app)
    assert snap["bays"][2].get("name") == "Blue-1" and snap["bays"][0]["kind"] == "empty"
    assert snap["bays"][0]["bay"] == "usb 2-1.1", "remembered"


def test_bay_names_without_numbers_are_remembered(app, sim_drive):
    sim_drive("a-1", bay="left")
    sim_drive("b-1", bay="right")
    drive_manager.poll(app)
    assert [b["kind"] for b in tv.build_snapshot(app)["bays"]][:2] == ["blank", "blank"]
    os.rename(os.path.join(app.config["SIM_DRIVE_ROOT"], "a-1"), os.path.join(app.config["SIM_DRIVE_ROOT"], ".a-1"))
    drive_manager.poll(app)
    bays = tv.build_snapshot(app)["bays"]
    assert bays[0]["kind"] == "empty" and bays[0]["bay"] == "left" and bays[1]["bay"] == "right"


def test_offsite_list_leaves_out_erased_drives(app, initialized_drive):
    from app.models import Drive
    d = initialized_drive("Grey-9")
    d.present, d.fs_uuid = False, None                  # its SSD was re-initialized under another name
    db.session.commit()
    assert "Grey-9" not in [o["name"] for o in tv.build_snapshot(app)["offsite"]]
    d = db.session.get(Drive, d.id)
    d.fs_uuid = "abc"
    db.session.commit()
    assert "Grey-9" in [o["name"] for o in tv.build_snapshot(app)["offsite"]]


def test_canvas_never_draws_control_characters():
    cv = tv._Canvas(20, 1)
    cv.put(0, 0, "\x1b[31mred\x07‮")
    line = cv.lines(color=False)[0]
    assert "\x1b" not in line and "\x07" not in line and "‮" not in line and line.startswith("[31mred")


def test_safe_term():
    assert terminal.safe_term("xterm-256color") == "xterm-256color"
    assert terminal.safe_term("Blue-1 FAILED, replace now") == "?"
    assert terminal.safe_term("x" * 33) == "?" and terminal.safe_term(None) == "?"


def _server_session(srv):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        live = [s for s in list(srv.sessions) if s.live]
        if live:
            return live[0]
        time.sleep(0.05)
    raise AssertionError("no live session")


def test_a_client_that_stops_reading_is_dropped(app, ssh_server):
    """Even with a huge SSH window (nothing piles up in the channel), output waiting in the
    socket buffer counts: above 1 MiB the connection is dropped and the memory freed."""
    srv = ssh_server()

    async def go():
        async with await _connect(srv.port) as conn:
            proc = await conn.create_process(term_type="xterm", term_size=(120, 34), window=1 << 30)
            await _read_until(proc.stdout, " Log: ")
            sess = _server_session(srv)
            t = sess.conn._transport
            srv.loop.call_soon_threadsafe(setattr, t, "get_write_buffer_size", lambda: 2 << 20)
            proc.change_terminal_size(100, 30)                   # a redraw: refused, connection dropped
            await asyncio.wait_for(conn.wait_closed(), 10)
        assert _wait_for(lambda: not srv.sessions and not srv.conns)

    _run(go())


def test_window_changes_are_coalesced_and_count_as_input(app, ssh_server):
    srv = ssh_server()

    async def go():
        async with await _connect(srv.port) as conn:
            proc = await conn.create_process(term_type="xterm", term_size=(120, 34))
            await _read_until(proc.stdout, " Log: ")
            for i in range(40):
                proc.change_terminal_size(100 + i % 2, 30)
            await asyncio.sleep(1.0)
            out = await asyncio.wait_for(proc.stdout.read(1 << 20), 5)
            assert out.count("\x1b[2J") <= 3, "40 window changes: one or two redraws"
            for _ in range(700):                                  # a resize flood
                proc.change_terminal_size(80, 24)
            await _read_until(proc.stdout, "Too much input")
            await asyncio.wait_for(proc.wait_closed(), 10)

    _run(go())


def test_concurrent_sessions_respect_the_limit_and_channels_per_connection(app, ssh_server):
    srv = ssh_server(max_sessions=2)

    async def go():
        conns = [await _connect(srv.port) for _ in range(3)]
        try:
            opens = [c.create_process(term_type="xterm", term_size=(80, 24)) for c in conns for _ in range(2)]
            procs = await asyncio.gather(*opens, return_exceptions=True)
            await asyncio.sleep(1.5)
            assert len([s for s in list(srv.sessions) if s.live]) <= 2
            busy = 0
            for p in procs:
                if isinstance(p, Exception):
                    continue
                try:
                    out = await asyncio.wait_for(p.stdout.read(65536), 3)
                except asyncio.TimeoutError:
                    out = ""
                busy += "too many viewers" in out
            assert busy >= 4
            # More than two sessions on one connection: refused.
            more = await asyncio.gather(*[conns[0].create_session(asyncssh.SSHClientSession, term_type="xterm")
                                          for _ in range(4)], return_exceptions=True)
            assert any(isinstance(m, asyncssh.ChannelOpenError) for m in more)
        finally:
            for c in conns:
                c.close()
                await c.wait_closed()

    _run(go())


def test_connections_per_address_and_idle_connections(app, ssh_server, monkeypatch):
    monkeypatch.setattr(terminal, "NO_SESSION_SECONDS", 1)
    srv = ssh_server(per_ip=2)

    async def go():
        a = await _connect(srv.port)
        b = await _connect(srv.port)
        with pytest.raises((asyncssh.Error, OSError)):
            c = await _connect(srv.port)
            await asyncio.wait_for(c.run("x", check=False), 5)
        # A connection whose session ended is closed after NO_SESSION_SECONDS.
        r = await asyncio.wait_for(a.run("x", check=False), 10)
        assert "commands are not run" in r.stdout
        await asyncio.wait_for(a.wait_closed(), 10)
        b.close()
        await b.wait_closed()

    _run(go())
    assert _wait_for(lambda: not srv.conns)


def test_only_locale_variables_are_accepted_and_term_is_checked(app, ssh_server):
    srv = ssh_server()

    async def go():
        async with await _connect(srv.port) as conn:
            proc = await conn.create_process(term_type="Blue-1 FAILED, replace now", term_size=(120, 34),
                                             env={"LANG": "C", "EVIL": "x" * 20000})
            await _read_until(proc.stdout, " Log: ")
            sess = _server_session(srv)
            env = dict(sess.chan.get_environment())
            assert "EVIL" not in env and env.get("LANG") == "C"
            assert not sess.unicode, "LANG=C: ASCII drawing"
            proc.stdin.write("q")
            await _read_until(proc.stdout, "Disconnected")

    _run(go())
    assert _wait_for(lambda: Event.query.filter_by(code="TERMINAL_CONNECT").count() == 1)
    msg = Event.query.filter_by(code="TERMINAL_CONNECT").one().message
    assert "(? 120x34)" in msg and "FAILED" not in msg
    import logging
    assert logging.getLogger("asyncssh").level == logging.WARNING


def test_pause_freezes_only_the_log_and_ends_by_itself(app, ssh_server, sim_drive, monkeypatch):
    from app.services.events import event
    monkeypatch.setattr(terminal, "PAUSE_SECONDS", 3)
    apply_settings(app, {"TERMINAL_REFRESH_SECONDS": "1"})
    srv = ssh_server()

    async def go():
        async with await _connect(srv.port) as conn:
            proc = await conn.create_process(term_type="xterm", term_size=(120, 34))
            await _read_until(proc.stdout, " Log: ")
            proc.stdin.write(" ")                                  # space no longer pauses
            await asyncio.sleep(0.5)
            proc.stdin.write("p")
            await _read_until(proc.stdout, "LOG PAUSED")
            await asyncio.to_thread(lambda: _in_app(app, lambda: (
                event("INFO", "LOOK_HERE", "a new event while paused"),
                sim_drive("blank-7"), drive_manager.poll(app))))
            seen = await _read_until(proc.stdout, "blank SSD")     # the bays stay live
            assert "LOOK_HERE" not in CSI_ANY.sub("", seen)
            rest = await _read_until(proc.stdout, "LOOK_HERE", timeout=10)   # resumed by itself
            assert "Pause" in CSI_ANY.sub("", rest)
            proc.stdin.write("q")
            await _read_until(proc.stdout, "Disconnected")

    _run(go())


def _in_app(app, fn):
    with app.app_context():
        return fn()


def test_a_render_error_closes_one_viewer_and_the_refresh_goes_on(app, ssh_server, monkeypatch):
    apply_settings(app, {"TERMINAL_REFRESH_SECONDS": "1"})
    srv = ssh_server()
    real = tv.render
    state = {"boom": False}

    def render(snap, cols, rows, **kw):
        if state["boom"] and cols == 99:
            raise ValueError("render bug at 99 columns")
        return real(snap, cols, rows, **kw)
    monkeypatch.setattr(tv, "render", render)

    async def go():
        async with await _connect(srv.port) as c1, await _connect(srv.port) as c2:
            bad = await c1.create_process(term_type="xterm", term_size=(99, 30))
            good = await c2.create_process(term_type="xterm", term_size=(120, 34))
            await _read_until(bad.stdout, "Log")
            await _read_until(good.stdout, " Log: ")
            state["boom"] = True
            await _read_until(bad.stdout, "Display error")
            await asyncio.sleep(2.5)
            assert srv._refresh_task is not None and not srv._refresh_task.done()
            t1 = await _read_until(good.stdout, ":")               # the clock still ticks
            assert t1
            good.stdin.write("q")
            await _read_until(good.stdout, "Disconnected")

    _run(go())


def test_refresh_task_is_restarted_if_it_ends(app, ssh_server):
    srv = ssh_server()
    first = srv._refresh_task
    srv.loop.call_soon_threadsafe(first.cancel)
    assert _wait_for(lambda: first.done())
    # A cancelled task (the shutdown path) is not restarted; an exception is.
    async def boom():
        raise RuntimeError("refresh bug")
    fut = asyncio.run_coroutine_threadsafe(asyncio.sleep(0), srv.loop)
    fut.result(5)

    def inject():
        t = srv.loop.create_task(boom())
        t.add_done_callback(srv._refresh_done)
        srv._refresh_task = t
    srv.loop.call_soon_threadsafe(inject)
    assert _wait_for(lambda: srv._refresh_task is not None and srv._refresh_task is not first
                     and not srv._refresh_task.done() and srv._refresh_task.get_coro().__name__ == "_refresh_loop",
                     timeout=5)
    assert _wait_for(lambda: Event.query.filter_by(code="TERMINAL_REFRESH_FAILED").count() == 1)


def test_dead_thread_is_reported_alerted_and_restarted(app, monkeypatch):
    from app.services import alerts, watchdog
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    monkeypatch.setitem(app.config, "TERMINAL_SSH_PORT", port)
    monkeypatch.setitem(app.config, "TERMINAL_HOST_KEY", str(app.config["SIM_DRIVE_ROOT"]) + "-hostkey")
    monkeypatch.setenv("TERMINAL_BIND", "127.0.0.1")
    monkeypatch.setitem(app.config, "TERMINAL_BIND", "127.0.0.1")
    try:
        srv = terminal.start(app)
        assert srv is not None and srv.running and terminal.problem() is None

        def die():
            raise SystemExit("injected")
        srv.loop.call_soon_threadsafe(die)
        srv.thread.join(10)
        assert not srv.running
        assert _wait_for(lambda: Event.query.filter_by(code="TERMINAL_STOPPED").count() == 1)
        assert "off" in terminal.problem()
        found = [a for a in alerts.collect(app) if "status readout" in a.short]
        assert len(found) == 1 and not found[0].down, "a warning; Kuma stays up"
        assert terminal.check(app) is None, "not before RESTART_SECONDS"
        monkeypatch.setattr(terminal, "RESTART_SECONDS", 0)
        found = watchdog.check_once(app)
        assert any("started again" in f for f in found)
        assert terminal.server().running and terminal.server().port == port
        ev = Event.query.filter_by(code="TERMINAL_RESTARTED").one()
        assert ev.level == "WARNING"
        assert terminal.check(app) is None
    finally:
        terminal.stop()
    assert terminal.problem() is None


def test_port_in_use_is_tried_again(app, tmp_path):
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    srv = terminal.StatusServer(app, bind="127.0.0.1", port=port, host_key_path=str(tmp_path / "k"),
                                listen_retry_seconds=20)
    try:
        t0 = time.monotonic()
        assert srv.start() is False and time.monotonic() - t0 < 10
        assert srv.retrying and srv.thread.is_alive() and "trying again" in \
            Event.query.filter_by(code="TERMINAL_LISTEN_FAILED").one().message
        blocker.close()
        assert _wait_for(lambda: srv.running, timeout=15)
        assert _wait_for(lambda: Event.query.filter_by(code="TERMINAL_LISTENING").count() == 1)
    finally:
        blocker.close()
        srv.stop()
    assert not srv.thread.is_alive()


def test_stop_is_quick_with_a_stalled_connection(app, ssh_server):
    srv = ssh_server()
    raw = socket.create_connection(("127.0.0.1", srv.port))       # never sends its banner

    async def go():
        conn = await _connect(srv.port)
        proc = await conn.create_process(term_type="xterm", term_size=(120, 34))
        await _read_until(proc.stdout, " Log: ")
        t0 = time.monotonic()
        await asyncio.to_thread(srv.stop)
        assert time.monotonic() - t0 < 4.5
        rest = await _read_until(proc.stdout, "321Backup is stopping")
        assert rest
        conn.close()
        await conn.wait_closed()

    try:
        _run(go())
    finally:
        raw.close()


def test_capacity_split_matches_web_bar():
    b = {"capacity_bytes": 1000, "free_bytes": 600, "used_bytes": 400, "reserve_bytes": 100}
    assert tv.capacity_split(b) == {"cap": 1000, "used": 400, "usable": 500, "reserve": 100}
    # reserve larger than free: capped at free, nothing usable
    assert tv.capacity_split({**b, "free_bytes": 50, "reserve_bytes": 100})["usable"] == 0
    # used not reported: capacity - free
    assert tv.capacity_split({**b, "used_bytes": None})["used"] == 400
    assert tv.capacity_split({**b, "free_bytes": None}) is None
    assert tv.capacity_split({**b, "capacity_bytes": 0}) is None


def test_bar_cells_always_fill_width_and_show_small_parts():
    for used, res, width in ((400, 100, 20), (1, 1, 10), (999, 1, 4), (0, 0, 7), (1000, 0, 9)):
        sp = {"cap": 1000, "used": used, "reserve": res, "usable": max(0, 1000 - used - res)}
        nu, nf, nr = tv.bar_cells(sp, width)
        assert nu + nf + nr == width and min(nu, nf, nr) >= 0
        if used:
            assert nu >= 1
        if res and width - nu > 0:
            assert nr >= 1


def test_fmt_short():
    assert tv.fmt_short(153 * 1024 ** 3) == "153G"
    assert tv.fmt_short(1.2 * 1024 ** 4) == "1.2T"
    assert tv.fmt_short(None) == "?"


def test_oldest_and_range_in_compact():
    text = tv.plain_text(_one(drive_bay(1, "Blue-1")), 70, 24)
    assert "11-18 to 12-01 (14)" in text and "used 33%" in text


# ── bays-first layout (default) ──────────────────────────────────────────

@pytest.mark.parametrize("cols,rows", [(100, 22), (108, 28), (120, 30), (120, 34), (135, 36), (160, 45), (300, 120)])
def test_bays_layout_2x2(cols, rows):
    assert tv.layout_for(cols, rows) == "bays"
    text = check_frame(tv.render(demo_snapshot(), cols, rows), cols, rows)
    lines = text.splitlines()
    r1 = next(i for i, ln in enumerate(lines) if "Bay 1" in ln)
    r3 = next(i for i, ln in enumerate(lines) if "Bay 3" in ln)
    assert "Bay 2" in lines[r1] and "Bay 4" in lines[r3] and r3 > r1 + 3, "2x2"
    assert lines[r1].index("Bay 2") >= cols // 2 - 1, "the grid spans the full width"
    for want in ("Blue-1", "SAFE TO REMOVE", "DO NOT REMOVE", "State", "Newest", "Space"):
        assert want in text, want
    assert "Alerts (" not in text, "no alerts column"
    assert lines[-1].startswith("q Quit  l Log: small  p Pause")
    # small log: at most 3 event lines, under a rule
    log_at = next(i for i, ln in enumerate(lines) if ln.startswith("── Log"))
    assert log_at > r1 and len(lines) - 1 - (log_at + 1) <= tv.SMALL_LOG_LINES
    assert "NIGHT_COPIED" in text and "VERIFY_OK" not in text


def test_bays_layout_2x2_when_narrow():
    assert tv.layout_for(80, 24) == "bays"
    lines = check_frame(tv.render(demo_snapshot(), 80, 24), 80, 24).splitlines()
    r1 = next(i for i, ln in enumerate(lines) if "Bay 1" in ln)
    r3 = next(i for i, ln in enumerate(lines) if "Bay 3" in ln)
    assert "Bay 2" in lines[r1] and "Bay 4" in lines[r3] and r3 > r1


def test_log_off_shows_no_log_but_keeps_alerts():
    text = check_frame(tv.render(demo_snapshot(), 120, 30, log="off"), 120, 30)
    assert "Log" not in text.replace("l Log: off", "") and "NIGHT_COPIED" not in text
    assert "temperature is 63" in text and "Grey-3 was removed" in text
    assert text.splitlines()[-1].startswith("q Quit  l Log: off  ")
    assert "Pause" not in text.splitlines()[-1]


def test_log_big_falls_back_to_bays_on_small_screens():
    assert tv.layout_for(100, 28, "big") == "bays"
    assert tv.layout_for(120, 34, "big") == "full"
    assert tv.layout_for(120, 34, "off") == "bays"


def test_bad_log_mode_is_small():
    assert tv.render(demo_snapshot(), 120, 30, log="nonsense") == tv.render(demo_snapshot(), 120, 30)


def test_bays_layout_no_alerts_and_extra_devices():
    snap = demo_snapshot()
    snap["alerts"] = []
    snap["errors"] = {}
    snap["extra"] = [dict(snap["bays"][2], pos=5), dict(snap["bays"][0], pos=6, name="Blue-9")]
    text = check_frame(tv.render(snap, 120, 30), 120, 30)
    assert "No alerts. Everything is fine." in text
    assert "Also connected (2):" in text and "Blue-9 (safe)" in text


def test_bays_layout_many_alerts_capped():
    snap = demo_snapshot()
    snap["alerts"] = [{"level": "warning", "message": f"warning {i}"} for i in range(7)]
    text = check_frame(tv.render(snap, 120, 30), 120, 30)
    assert "warning 0" in text and "warning 1" in text and "more alerts" in text and "warning 6" not in text


@pytest.mark.parametrize("cols,rows", [(72, 16), (96, 16), (200, 18)])
def test_bays_layout_short_screens_keep_the_boxes(cols, rows):
    text = check_frame(tv.render(demo_snapshot(), cols, rows), cols, rows)
    assert "SAFE TO REMOVE" in text and "DO NOT REMOVE" in text and "Blue-1" in text


def test_badge_is_a_centred_slim_band():
    cv = tv._Canvas(40, 9)
    tv._put_badge(cv, 0, 0, 40, 9, ("SAFE TO REMOVE", tv.C_SAFE))
    rows = [i for i, ln in enumerate(cv.lines()) if "44" in ln]
    assert rows == [3, 4, 5], "3-row band, centred in 9 rows"
    text = [tv.visible(ln) for ln in cv.lines(False)]
    assert "S A F E   T O   R E M O V E" in text[4]
    left, right = text[4].index("S"), 40 - len(text[4].rstrip())
    assert abs(left - right) <= 1, "centred"
    cv = tv._Canvas(30, 5)
    tv._put_badge(cv, 0, 0, 30, 5, ("TAKE THIS ONE", tv.C_TAKE, "SAFE TO REMOVE"))
    text = [tv.visible(ln) for ln in cv.lines(False)]
    assert [i for i, t in enumerate(text) if t.strip()] == [1, 2]
    cv = tv._Canvas(30, 3)
    tv._put_badge(cv, 0, 0, 30, 3, ("TAKE THIS ONE", tv.C_TAKE, "SAFE TO REMOVE"))
    assert [i for i, ln in enumerate(cv.lines()) if "42" in ln] == [0, 1], "no lopsided padding"
    assert tv._spread("SAFE TO REMOVE", 15) == "SAFE TO REMOVE"
    assert tv._spread("SAFE TO REMOVE", 18) == "SAFE  TO  REMOVE"
