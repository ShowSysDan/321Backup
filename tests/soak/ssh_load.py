#!/usr/bin/env python3
"""
SSH load for the soak test: viewers of the status readout (app/services/terminal.py).

Run by soak.py in its own process (so clients can be killed with SIGKILL), never by
pytest. Modes:

    ssh_load.py hold  PORT N SECONDS     N live viewers (PTY) that stay connected,
                                         resize and press w/p now and then, and
                                         reconnect if dropped
    ssh_load.py churn PORT W SECONDS     W workers that connect and disconnect in
                                         every way a client can: q, closing the
                                         connection, exec, no PTY, sftp (refused),
                                         kill -9 of a client process, SIGSTOP then
                                         kill, TCP reset, half handshakes
    ssh_load.py one   PORT               one viewer that reads until it is killed
                                         (the kill -9 / SIGSTOP target)

hold and churn print one JSON line with their counts on stdout when they end (after
SECONDS, or SIGTERM).
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import signal
import socket
import struct
import sys
import time
import warnings
from collections import Counter

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    import asyncssh

CSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
HERE = os.path.abspath(__file__)
counts: Counter = Counter()
errors: list[str] = []


def note_error(what: str, exc: BaseException | str) -> None:
    counts["error_" + what] += 1
    if len(errors) < 30:
        errors.append(f"{what}: {type(exc).__name__ if not isinstance(exc, str) else ''} {exc}"[:300])


def source_addr() -> str:
    """A random loopback source address (127.0.0.2-254): the readout allows at most 4
    connections per client address, and the soak plays many clients at once."""
    import random
    return f"127.0.0.{random.randint(2, 254)}"


async def connect(port: int, username: str = "status"):
    return await asyncssh.connect("127.0.0.1", port, username=username, known_hosts=None,
                                  client_keys=[], agent_path=None, password=None,
                                  connect_timeout=20, local_addr=(source_addr(), 0))


async def read_until(stream, needle: str, timeout: float = 20.0) -> str:
    buf = ""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while needle not in CSI.sub("", buf):
        left = end - loop.time()
        if left <= 0:
            raise TimeoutError(f"{needle!r} not seen")
        chunk = await asyncio.wait_for(stream.read(65536), timeout=left)
        if not chunk:
            raise EOFError(f"stream ended before {needle!r}")
        buf += chunk
    return buf


async def drain(stream, seconds: float) -> int:
    n = 0
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while True:
        left = end - loop.time()
        if left <= 0:
            return n
        try:
            chunk = await asyncio.wait_for(stream.read(65536), timeout=left)
        except asyncio.TimeoutError:
            return n
        if not chunk:
            return n
        n += len(chunk)


# ── hold ─────────────────────────────────────────────────────────────────

async def viewer(port: int, idx: int, stop: asyncio.Event, rng: random.Random) -> None:
    sizes = [(120, 34), (160, 45), (100, 28), (80, 24), (200, 60), (300, 120)]
    while not stop.is_set():
        try:
            async with await connect(port, "ascii" if idx % 4 == 3 else "status") as conn:
                w, h = sizes[idx % len(sizes)]
                proc = await conn.create_process(term_type="xterm-256color", term_size=(w, h))
                await read_until(proc.stdout, "Quit")
                counts["hold_connected"] += 1
                while not stop.is_set():
                    got = await drain(proc.stdout, rng.uniform(15, 40))
                    counts["hold_bytes"] += got
                    if got == 0:
                        counts["hold_silent_period"] += 1
                    if proc.stdout.at_eof():
                        counts["hold_dropped"] += 1
                        break
                    r = rng.random()
                    if r < 0.4:
                        w, h = rng.choice(sizes)
                        proc.change_terminal_size(w, h)
                        counts["hold_resize"] += 1
                    elif r < 0.6:
                        proc.stdin.write("w")
                        counts["hold_key_w"] += 1
                    elif r < 0.7:
                        proc.stdin.write("p")
                        await asyncio.sleep(2)
                        proc.stdin.write("p")
                        counts["hold_key_p"] += 1
                if stop.is_set():
                    proc.stdin.write("q")
                    await drain(proc.stdout, 3)
        except (OSError, asyncssh.Error, TimeoutError, EOFError, asyncio.TimeoutError) as exc:
            note_error("hold", exc)
            counts["hold_reconnect"] += 1
            await asyncio.sleep(2)


async def hold(port: int, n: int, seconds: float) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    loop.call_later(seconds, stop.set)
    rng = random.Random(4321)
    await asyncio.gather(*(viewer(port, i, stop, rng) for i in range(n)))


# ── churn ────────────────────────────────────────────────────────────────

async def _spawn_one(port: int):
    return await asyncio.create_subprocess_exec(
        sys.executable, HERE, "one", str(port),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)


async def act_graceful(port, rng):
    async with await connect(port) as conn:
        proc = await conn.create_process(term_type="xterm", term_size=(120, 34))
        await read_until(proc.stdout, "Quit")
        await drain(proc.stdout, rng.uniform(0.5, 4))
        proc.stdin.write("q")
        await read_until(proc.stdout, "Disconnected", 10)


async def act_drop(port, rng):
    conn = await connect(port)
    try:
        proc = await conn.create_process(term_type="xterm", term_size=(110, 30))
        await read_until(proc.stdout, "Quit")
        await drain(proc.stdout, rng.uniform(0.2, 3))
    finally:
        conn.close()                    # no q, no channel close: the connection just goes
        await conn.wait_closed()


async def act_exec(port, rng):
    async with await connect(port) as conn:
        r = await asyncio.wait_for(conn.run("rm -rf / ; cat /etc/passwd", check=False), 30)
        if "commands are not run" not in (r.stdout or ""):
            raise RuntimeError("exec did not get the snapshot")


async def act_notty(port, rng):
    async with await connect(port) as conn:
        r = await asyncio.wait_for(conn.run(check=False), 30)       # shell, no PTY
        if "live view" not in (r.stdout or ""):
            raise RuntimeError("no-PTY session did not get the snapshot")


async def act_sftp(port, rng):
    async with await connect(port) as conn:
        try:
            await conn.start_sftp_client()
        except (asyncssh.Error, OSError):
            return
        raise RuntimeError("sftp was not refused")


async def act_kill9(port, rng):
    p = await _spawn_one(port)
    await asyncio.sleep(rng.uniform(1, 6))
    p.kill()
    await p.wait()


async def act_stall(port, rng, seconds=None):
    """SIGSTOP a viewer (stops reading and answering keepalives), then kill -9 it."""
    p = await _spawn_one(port)
    await asyncio.sleep(rng.uniform(2, 4))
    p.send_signal(signal.SIGSTOP)
    await asyncio.sleep(seconds if seconds is not None else rng.uniform(5, 15))
    p.kill()
    p.send_signal(signal.SIGCONT)
    await p.wait()


async def act_rst(port, rng):
    """TCP connect, read the banner, then reset the connection (SO_LINGER 0)."""
    loop = asyncio.get_running_loop()
    s = socket.socket()
    s.setblocking(False)
    try:
        s.bind((source_addr(), 0))
        await loop.sock_connect(s, ("127.0.0.1", port))
        await asyncio.wait_for(loop.sock_recv(s, 256), 10)
        if rng.random() < 0.5:
            await loop.sock_sendall(s, b"SSH-2.0-soak\r\n")
            await asyncio.sleep(rng.uniform(0, 1))
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    finally:
        s.close()


async def act_auth_only(port, rng):
    """Authenticate, open no session, close after a while (the 60 s no-session timer)."""
    conn = await connect(port)
    await asyncio.sleep(rng.uniform(0.5, 3))
    conn.close()
    await conn.wait_closed()


ACTIONS = [(act_graceful, 25), (act_drop, 20), (act_exec, 8), (act_notty, 8), (act_sftp, 5),
           (act_kill9, 15), (act_stall, 6), (act_rst, 8), (act_auth_only, 5)]


async def churn_worker(port: int, idx: int, stop: asyncio.Event) -> None:
    rng = random.Random(1000 + idx)
    funcs = [f for f, _w in ACTIONS]
    weights = [w for _f, w in ACTIONS]
    while not stop.is_set():
        fn = rng.choices(funcs, weights)[0]
        name = fn.__name__[4:]
        try:
            await asyncio.wait_for(fn(port, rng), 60)
            counts["churn_" + name] += 1
        except Exception as exc:          # noqa: BLE001 - counted, the load goes on
            note_error(name, exc)
        await asyncio.sleep(rng.uniform(0.1, 1.5))


async def churn(port: int, workers: int, seconds: float, long_stall: bool) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    loop.call_later(seconds, stop.set)
    tasks = [churn_worker(port, i, stop) for i in range(workers)]
    if long_stall:
        async def long():
            # One viewer stopped long enough for the server's keepalive (30 s x 3) to drop it.
            await asyncio.sleep(30)
            if not stop.is_set():
                try:
                    await act_stall(port, random.Random(7), seconds=min(130, max(1, seconds - 60)))
                    counts["churn_long_stall"] += 1
                except Exception as exc:  # noqa: BLE001
                    note_error("long_stall", exc)
        tasks.append(long())
    await asyncio.gather(*tasks)


# ── one ──────────────────────────────────────────────────────────────────

async def one(port: int) -> None:
    conn = await connect(port)
    proc = await conn.create_process(term_type="xterm-256color", term_size=(160, 45))
    while True:
        chunk = await proc.stdout.read(65536)
        if not chunk:
            return


def main(argv: list[str]) -> int:
    mode, port = argv[0], int(argv[1])
    t0 = time.monotonic()
    try:
        if mode == "hold":
            asyncio.run(hold(port, int(argv[2]), float(argv[3])))
        elif mode == "churn":
            asyncio.run(churn(port, int(argv[2]), float(argv[3]), len(argv) > 4 and argv[4] == "long"))
        elif mode == "one":
            asyncio.run(one(port))
            return 0
        else:
            print(f"unknown mode {mode}", file=sys.stderr)
            return 2
    finally:
        if mode != "one":
            print(json.dumps({"mode": mode, "seconds": round(time.monotonic() - t0),
                              "counts": dict(counts), "errors": errors}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
