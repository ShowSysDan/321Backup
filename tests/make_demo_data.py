#!/usr/bin/env python3
"""
Build fake 02:00 refresh output for 321Backup development and tests.

The test suite imports this module; humans can run it to get a realistic
SOURCE_ROOT, refresh log and a throw-away PostgreSQL cluster for the dev server:

    venv/bin/python tests/make_demo_data.py --out devdata --nights 5 \
        --pg-bin /usr/lib/postgresql/16/bin --start-cluster devdata/pgcluster

That creates (under --out):

    pgbackups/YYYY-MM-DD/{globals.sql, ProductionDatabase.dump, wikijs.dump}
    pg-refresh.log               one "=== refresh start -> ..." run per night
    simdrives/{blank1,blank2}/   two blank simulated dock drives (size_bytes files)

and prints the settings to put in .env (first-boot seed values). With
--start-cluster it also initdb's and starts a private PostgreSQL cluster
(unix socket only) holding the live "test copies" ProductionDatabase and
wikijs, which the verify restore compares against. Stop it with --stop-cluster.

PostgreSQL refuses to run as root, so when this runs as root the server is
started as the unprivileged OS user ``pgtest`` (created if missing) via
``runuser``. The cluster's superuser role is ``backup321`` with trust auth,
matching the LOCAL_PG_USER default.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import pwd
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta

PG_USER = "backup321"
OS_USER = "pgtest"
DATABASES = ("ProductionDatabase", "wikijs")

# Values that stress COPY text-format escaping and CSV quoting.
NASTY_TEXTS = [
    "plain",
    "tab\there",
    "new\nline",
    "carriage\rreturn",
    "crlf\r\nend",
    "back\\slash",
    "\\N",
    "quote \"double\" and 'single'",
    "comma, separated",
    "unicode é ü ñ 日本語 🎭",
    "",
    "  leading and trailing  ",
    "\\.",
    "trailing backslash \\",
]

PRODUCTION_SQL = r"""
CREATE ROLE app_owner NOLOGIN;
CREATE ROLE "Theater Staff" NOLOGIN;
CREATE SCHEMA theater321 AUTHORIZATION app_owner;

CREATE TABLE public."Customers" (
    id serial PRIMARY KEY,
    "FullName" text NOT NULL,
    email text,
    created_at timestamp NOT NULL DEFAULT '2026-01-01 00:00:00'
);
CREATE TABLE theater321."Performances" (
    perf_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title text NOT NULL,
    starts_at timestamp NOT NULL
);
CREATE TABLE theater321."Ticket Sales" (
    id serial PRIMARY KEY,
    customer_id int NOT NULL REFERENCES public."Customers"(id),
    perf_id bigint NOT NULL REFERENCES theater321."Performances"(perf_id),
    price numeric(10,2) NOT NULL,
    notes text,
    payload bytea,
    tags text[]
);
CREATE TABLE theater321.lowercase_empty (id int PRIMARY KEY);
CREATE SEQUENCE theater321.order_no_seq START 1000;
CREATE INDEX ticket_sales_perf_idx ON theater321."Ticket Sales"(perf_id);
CREATE VIEW theater321.sales_by_performance AS
    SELECT p.title, count(*) AS tickets, sum(s.price) AS revenue
    FROM theater321."Ticket Sales" s JOIN theater321."Performances" p USING (perf_id)
    GROUP BY p.title;
ALTER TABLE theater321."Performances" OWNER TO app_owner;
ALTER TABLE theater321."Ticket Sales" OWNER TO app_owner;
GRANT USAGE ON SCHEMA theater321 TO "Theater Staff";
GRANT SELECT ON theater321.sales_by_performance TO "Theater Staff";

INSERT INTO public."Customers" ("FullName", email)
    SELECT 'Customer ' || g, 'c' || g || '@example.invalid' FROM generate_series(1, 300) g;
INSERT INTO theater321."Performances" (title, starts_at)
    SELECT 'Show #' || g, timestamp '2026-10-01 19:30' + g * interval '1 day'
    FROM generate_series(1, 20) g;
INSERT INTO theater321."Ticket Sales" (customer_id, perf_id, price, notes, payload, tags)
    SELECT 1 + (g % 300), 1 + (g % 20), (g % 90) + 9.99,
           'ticket ' || g, decode(lpad(to_hex(g), 8, '0'), 'hex'), ARRAY['row', g::text]
    FROM generate_series(1, 700) g;
SELECT nextval('theater321.order_no_seq');
"""

WIKIJS_SQL = r"""
CREATE TABLE pages (id serial PRIMARY KEY, path text UNIQUE NOT NULL, content text);
CREATE TABLE "pageHistory" (id serial PRIMARY KEY, "pageId" int REFERENCES pages(id), action text);
INSERT INTO pages (path, content) SELECT 'docs/page-' || g, repeat('wiki text ', 20) FROM generate_series(1, 120) g;
INSERT INTO "pageHistory" ("pageId", action) SELECT 1 + g % 120, 'updated' FROM generate_series(1, 240) g;
"""


def _sql_literal(s: str) -> str:
    return "E'" + s.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") \
        .replace("\r", "\\r").replace("\t", "\\t") + "'"


def nasty_rows_sql() -> str:
    """Rows in "Ticket Sales" whose notes / payload hold every awkward value (and NULLs)."""
    lines = []
    for i, txt in enumerate(NASTY_TEXTS):
        payload = "'\\x00ff5c0a0d09'::bytea" if i % 2 == 0 else "NULL"
        lines.append(f"INSERT INTO theater321.\"Ticket Sales\" (customer_id, perf_id, price, notes, payload, tags) "
                     f"VALUES (1, 1, 1.00, {_sql_literal(txt)}, {payload}, ARRAY[{_sql_literal(txt)}, NULL]);")
    lines.append("INSERT INTO theater321.\"Ticket Sales\" (customer_id, perf_id, price, notes, payload) "
                 "VALUES (2, 2, 2.00, NULL, NULL);")
    return "\n".join(lines)


# ── Cluster ──────────────────────────────────────────────────────────────

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ensure_os_user(name: str = OS_USER) -> None:
    try:
        pwd.getpwnam(name)
    except KeyError:
        subprocess.run(["useradd", "-r", "-M", "-s", "/usr/sbin/nologin", name], check=True)


@dataclass
class PgCluster:
    """A private PostgreSQL cluster: data in ``base/data``, unix socket in ``base/sock``."""
    bin_dir: str
    base: str
    port: int
    user: str = PG_USER

    @property
    def data(self) -> str:
        return os.path.join(self.base, "data")

    @property
    def sock(self) -> str:
        return os.path.join(self.base, "sock")

    @property
    def logfile(self) -> str:
        return os.path.join(self.base, "postgres.log")

    def tool(self, name: str) -> str:
        return os.path.join(self.bin_dir, name)

    def _as_server_user(self, argv: list[str]) -> list[str]:
        if os.geteuid() == 0:
            return ["runuser", "-u", OS_USER, "--"] + argv
        return argv

    def init(self) -> None:
        if os.geteuid() == 0:
            ensure_os_user()
        os.makedirs(self.base, exist_ok=True)
        os.makedirs(self.sock, exist_ok=True)
        if os.geteuid() == 0:
            os.chmod(self.base, 0o755)
            pw = pwd.getpwnam(OS_USER)
            for p in (self.sock,):
                os.chown(p, pw.pw_uid, pw.pw_gid)
            if not os.path.exists(self.data):
                os.makedirs(self.data, mode=0o700)
                os.chown(self.data, pw.pw_uid, pw.pw_gid)
            if not os.path.exists(self.logfile):
                open(self.logfile, "a").close()
                os.chown(self.logfile, pw.pw_uid, pw.pw_gid)
        if not os.path.exists(os.path.join(self.data, "PG_VERSION")):
            subprocess.run(self._as_server_user([
                self.tool("initdb"), "-D", self.data, "-U", self.user, "--auth=trust",
                "-E", "UTF8", "--locale=C.UTF-8"]), check=True, stdout=subprocess.DEVNULL)

    def start(self) -> None:
        opts = (f"-p {self.port} -k {self.sock} -c listen_addresses='' -c fsync=off "
                f"-c shared_buffers=32MB -c max_connections=30")
        subprocess.run(self._as_server_user([
            self.tool("pg_ctl"), "-D", self.data, "-o", opts, "-l", self.logfile, "-w", "start"]),
            check=True, stdout=subprocess.DEVNULL)

    def stop(self) -> None:
        subprocess.run(self._as_server_user([
            self.tool("pg_ctl"), "-D", self.data, "-m", "fast", "-w", "stop"]),
            check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def conn(self, dbname: str = "postgres") -> list[str]:
        return ["-h", self.sock, "-p", str(self.port), "-U", self.user, "-d", dbname]

    def psql(self, dbname: str, sql: str) -> str:
        cp = subprocess.run([self.tool("psql"), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-At",
                             *self.conn(dbname)], input=sql.encode(), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, check=False)
        if cp.returncode != 0:
            raise RuntimeError(f"psql failed: {cp.stderr.decode()}")
        return cp.stdout.decode()

    def settings(self) -> dict:
        """321Backup settings that point at this cluster."""
        return {"PG_BIN_DIR": self.bin_dir, "LOCAL_PG_HOST": self.sock,
                "LOCAL_PG_PORT": str(self.port), "LOCAL_PG_USER": self.user}


def create_demo_databases(pg: PgCluster) -> None:
    """(Re)create ProductionDatabase and wikijs (the live 'test copies')."""
    for name in DATABASES:
        pg.psql("postgres", f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE);')
    pg.psql("postgres", 'DROP ROLE IF EXISTS app_owner; DROP ROLE IF EXISTS "Theater Staff";')
    pg.psql("postgres", 'CREATE DATABASE "ProductionDatabase" TEMPLATE template0;')
    pg.psql("ProductionDatabase", PRODUCTION_SQL + nasty_rows_sql())
    pg.psql("postgres", 'CREATE DATABASE "wikijs" TEMPLATE template0;')
    pg.psql("wikijs", WIKIJS_SQL)


def dump_databases(pg: PgCluster, dest: str, databases=DATABASES) -> None:
    """What refresh-test-db.sh writes: globals.sql + <db>.dump (pg_dump -Fc)."""
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, "globals.sql"), "wb") as fh:
        subprocess.run([pg.tool("pg_dumpall"), "--globals-only", *pg.conn()[:-2]], stdout=fh, check=True)
    for name in databases:
        subprocess.run([pg.tool("pg_dump"), "-Fc", "-f", os.path.join(dest, f"{name}.dump"),
                        *pg.conn(name)], check=True)


# ── Nights / refresh log ─────────────────────────────────────────────────

def write_script_sums(night_dir: str) -> None:
    """SHA256SUMS the way the patched refresh script writes it (docs/SCRIPT_PATCH.md)."""
    lines = []
    for name in sorted(os.listdir(night_dir)):
        p = os.path.join(night_dir, name)
        if name == "SHA256SUMS" or name.startswith(".") or not os.path.isfile(p):
            continue
        h = hashlib.sha256()
        with open(p, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        lines.append(f"{h.hexdigest()}  {name}\n")
    with open(os.path.join(night_dir, "SHA256SUMS"), "w") as fh:
        fh.writelines(lines)


def make_night(template_dir: str, source_root: str, night: date, *, script_sums: bool = False,
               pad_bytes: int = 0) -> str:
    """Copy a dumped template folder to SOURCE_ROOT/<night>. ``pad_bytes`` adds a filler file
    (extra data the script may leave in a night) so tests can control night sizes."""
    dest = os.path.join(source_root, night.isoformat())
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.copytree(template_dir, dest)
    if pad_bytes:
        with open(os.path.join(dest, "notes.txt"), "wb") as fh:
            fh.write((b"321Backup filler line\n" * (pad_bytes // 22 + 1))[:pad_bytes])
    if script_sums:
        write_script_sums(dest)
    return dest


def log_lines(source_root: str, night: date, status: str = "done",
              databases=DATABASES) -> list[str]:
    """Refresh-log lines for one run. status: done | failed | running."""
    d = night.isoformat()
    out = [f"{d} 02:00:01 === refresh start -> {source_root.rstrip('/')}/{d}"]
    for i, name in enumerate(databases):
        out.append(f"{d} 02:0{i + 1}:00 dumping {name}")
    if status == "failed":
        out.append(f"{d} 02:14:40 ERROR: refresh aborted with exit 1 at line 40")
        out.append(f"{d} 02:14:41 === refresh done")
    elif status == "done":
        out.append(f"{d} 02:31:07 === refresh done")
    return out


def write_refresh_log(path: str, runs: list[tuple[date, str]], source_root: str) -> None:
    """runs: [(night, status), ...] in log order."""
    lines: list[str] = []
    for night, status in runs:
        lines.extend(log_lines(source_root, night, status))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as fh:
        fh.write("\n".join(lines) + "\n")


def build_demo(out: str, pg: PgCluster, nights: int, end: date | None = None) -> dict:
    out = os.path.abspath(out)
    source_root = os.path.join(out, "pgbackups")
    template = os.path.join(out, ".dump-template")
    sim_root = os.path.join(out, "simdrives")
    log_path = os.path.join(out, "pg-refresh.log")
    os.makedirs(source_root, exist_ok=True)
    create_demo_databases(pg)
    shutil.rmtree(template, ignore_errors=True)
    dump_databases(pg, template)
    end = end or date.today()
    runs = []
    for i in range(nights - 1, -1, -1):
        n = end - timedelta(days=i)
        make_night(template, source_root, n, script_sums=(i % 2 == 0))
        runs.append((n, "done"))
    write_refresh_log(log_path, runs, source_root)
    for name, size in (("blank1", 512 * 1024 ** 2), ("blank2", 64 * 1024 ** 2)):
        d = os.path.join(sim_root, name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "size_bytes"), "w") as fh:
            fh.write(f"{size}\n")
    return {"SOURCE_ROOT": source_root, "REFRESH_LOG": log_path, "SIM_DRIVE_ROOT": sim_root,
            "DRIVE_BACKEND": "sim", "HOLD_FLAG_PATH": os.path.join(out, "hold-refresh"),
            "MOUNT_ROOT": os.path.join(out, "mnt"), "SYSLOG_ENABLED": "false", **pg.settings()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="devdata", help="output folder (default devdata)")
    ap.add_argument("--nights", type=int, default=5)
    ap.add_argument("--pg-bin", default="/usr/lib/postgresql/16/bin")
    ap.add_argument("--start-cluster", metavar="DIR", help="initdb (if needed) and start a cluster in DIR")
    ap.add_argument("--stop-cluster", metavar="DIR", help="stop the cluster in DIR and exit")
    ap.add_argument("--port", type=int, default=0, help="cluster port (default: a free one)")
    args = ap.parse_args(argv)

    if args.stop_cluster:
        PgCluster(args.pg_bin, os.path.abspath(args.stop_cluster), 0).stop()
        return 0
    if not args.start_cluster:
        ap.error("--start-cluster DIR is required to build dumps")
    pg = PgCluster(args.pg_bin, os.path.abspath(args.start_cluster), args.port or free_port())
    pg.init()
    pg.start()
    settings = build_demo(args.out, pg, args.nights)
    print("# first-boot settings for .env")
    for k, v in settings.items():
        print(f"{k}={v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
