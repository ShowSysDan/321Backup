"""pgtools against real pg_dump output: TOC parsing and COPY → CSV export."""
import pathlib
import os
import subprocess

import pytest

import make_demo_data as demo
from app.services import pgtools


@pytest.fixture
def dump(dump_template):
    return os.path.join(dump_template, "ProductionDatabase.dump")


def test_toc_real_dump(app, dump):
    t = pgtools.toc(app, dump)
    h = t["header"]
    assert h["dbname"] == "ProductionDatabase"
    assert h["format"] == "CUSTOM"
    assert h["server_version"].startswith("16")
    assert h["archive_created"]
    assert h["toc_entries"] == len(t["entries"]) or isinstance(h["toc_entries"], int)
    by = {(e["type"], e["schema"], e["name"]) for e in t["entries"]}
    assert ("SCHEMA", "-", "theater321") in by
    assert ("TABLE", "public", "Customers") in by
    assert ("TABLE", "theater321", "Ticket Sales") in by
    assert ("TABLE DATA", "theater321", "Ticket Sales") in by
    assert ("VIEW", "theater321", "sales_by_performance") in by
    assert ("SEQUENCE", "theater321", "order_no_seq") in by
    assert ("SEQUENCE SET", "theater321", "order_no_seq") in by
    assert any(e["type"] == "FK CONSTRAINT" and e["schema"] == "theater321" for e in t["entries"])
    assert any(e["type"] == "INDEX" and e["name"] == "ticket_sales_perf_idx" for e in t["entries"])
    owners = {e["name"]: e["owner"] for e in t["entries"] if e["type"] == "TABLE"}
    assert owners["Ticket Sales"] == "app_owner" and owners["Customers"] == demo.PG_USER
    assert t["counts"]["TABLE"] == 4
    assert set(pgtools.data_tables(t)) >= {("public", "Customers"), ("theater321", "Ticket Sales"),
                                           ("theater321", "Performances")}
    s = pgtools.toc_summary(t)
    assert s["table_count"] == 4 and s["table_data_count"] >= 3


def test_toc_errors(app, tmp_path):
    with pytest.raises(pgtools.PgToolError):
        pgtools.toc(app, str(tmp_path / "missing.dump"))
    junk = tmp_path / "junk.dump"
    junk.write_bytes(b"this is not a dump")
    with pytest.raises(pgtools.PgToolError):
        pgtools.toc(app, str(junk))


def test_parse_toc_synthetic():
    text = "\n".join([
        ";",
        "; Archive created at 2026-12-01 02:00:05 UTC",
        ";     dbname: ProductionDatabase",
        ";     TOC Entries: 3",
        ";     Format: CUSTOM",
        ";     Dumped from database version: 17.2",
        ";",
        "5; 2615 16390 SCHEMA - Sales Dept app_owner",
        "220; 1259 16391 TABLE Sales Dept Order \"Items\" app_owner",
        "3300; 0 16391 TABLE DATA Sales Dept Order \"Items\" ",
        "9; 826 1 DEFAULT ACL - DEFAULT PRIVILEGES FOR TABLES postgres",
    ])
    t = pgtools.parse_toc(text)
    assert t["header"]["toc_entries"] == 3 and t["header"]["server_version"] == "17.2"
    e = t["entries"]
    assert e[1] == {"id": 220, "type": "TABLE", "schema": "Sales Dept", "name": 'Order "Items"', "owner": "app_owner"}
    assert e[2]["type"] == "TABLE DATA" and e[2]["owner"] == "" and e[2]["name"] == 'Order "Items"'
    assert e[3]["type"] == "DEFAULT ACL"


def parse_pg_csv(data: str) -> list[list[str | None]]:
    """CSV parser that keeps NULL (unquoted empty) apart from "" — PostgreSQL CSV semantics."""
    rows, row, i, n = [], [], 0, len(data)
    while i < n:
        if data[i] == '"':
            i += 1
            val = []
            while True:
                if data[i] == '"':
                    if i + 1 < n and data[i + 1] == '"':
                        val.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                val.append(data[i])
                i += 1
            row.append("".join(val))
        else:
            j = i
            while j < n and data[j] not in ",\r\n":
                j += 1
            row.append(data[i:j] if j > i else None)
            i = j
        if i < n and data[i] == ",":
            i += 1
            if i >= n or data[i] in "\r\n":
                row.append(None)
            continue
        if i < n and data[i] == "\r":
            i += 1
        if i < n and data[i] == "\n":
            i += 1
        rows.append(row)
        row = []
    if row:
        rows.append(row)
    return rows


def psql_csv(pg, sql: str) -> str:
    cp = subprocess.run([pg.tool("psql"), "-X", "-q", *pg.conn("ProductionDatabase"), "-c",
                         f"COPY ({sql}) TO STDOUT WITH (FORMAT csv, HEADER true, FORCE_QUOTE *)"],
                        stdout=subprocess.PIPE, check=True)
    return cp.stdout.decode()


@pytest.mark.parametrize("schema,table,order", [
    ("theater321", "Ticket Sales", "id"),
    ("public", "Customers", "id"),
    ("theater321", "Performances", "perf_id"),
])
def test_csv_export_matches_psql(app, pg, dump, schema, table, order):
    ours = b"".join(pgtools.export_table_csv(app, dump, schema, table)).decode("utf-8")
    assert ours.endswith("\r\n")
    q = f'SELECT * FROM "{schema}"."{table}" ORDER BY {order}'
    theirs = psql_csv(pg, q)
    got = parse_pg_csv(ours)
    want = parse_pg_csv(theirs)
    assert got[0] == want[0], "header"
    key = got[0].index(order)
    assert sorted(got[1:], key=lambda r: int(r[key])) == want[1:]


def test_csv_nasty_values_roundtrip(app, dump):
    rows = parse_pg_csv(b"".join(pgtools.export_table_csv(app, dump, "theater321", "Ticket Sales")).decode())
    header = rows[0]
    notes = [r[header.index("notes")] for r in rows[1:]]
    for txt in demo.NASTY_TEXTS:
        assert txt in notes, repr(txt)
    assert None in notes, "NULL stays distinguishable from ''"
    assert "" in notes
    payloads = {r[header.index("payload")] for r in rows[1:]}
    assert "\\x00ff5c0a0d09" in payloads


def test_csv_export_errors(app, dump):
    with pytest.raises(pgtools.PgToolError):
        next(pgtools.export_table_csv(app, dump, "theater321", "no_such_table"))
    gen = pgtools.export_table_csv(app, dump, "public", "Customers")
    first = next(gen)
    assert first.startswith(b'"id","FullName"')
    gen.close()   # consumer stopped early: pg_restore must be terminated without error


@pytest.mark.parametrize("raw,expected", [
    (rb"\N", None),
    (rb"a\tb", b"a\tb"),
    (rb"back\\slash", b"back\\slash"),
    (rb"nl\nend\r", b"nl\nend\r"),
    (rb"\\N", b"\\N"),
    (rb"\x41\101\b\f\v", b"AA\x08\x0c\x0b"),
    (b"", b""),
])
def test_decode_copy_field(raw, expected):
    assert pgtools.decode_copy_field(raw) == expected


def test_parse_copy_header():
    assert pgtools.parse_copy_header('COPY theater321."Ticket Sales" (id, "Full ""Name""", x) FROM stdin;') == \
        ("theater321", "Ticket Sales", ["id", 'Full "Name"', "x"])
    with pytest.raises(ValueError):
        pgtools.parse_copy_header("SELECT 1")


def test_full_read_detects_truncation(app, dump, tmp_path):
    pgtools.full_read(app, dump)
    data = pathlib.Path(dump).read_bytes()
    cut = tmp_path / "cut.dump"
    cut.write_bytes(data[: len(data) * 2 // 3])
    pgtools.toc(app, str(cut))            # the TOC at the start still lists...
    with pytest.raises(pgtools.PgToolError):
        pgtools.full_read(app, str(cut))  # ...but the data is gone


def test_check_globals(tmp_path, dump_template):
    assert pgtools.check_globals(os.path.join(dump_template, "globals.sql")) == []
    assert pgtools.check_globals(str(tmp_path / "none.sql")) == ["none.sql missing"]
    (tmp_path / "e.sql").write_text("")
    assert pgtools.check_globals(str(tmp_path / "e.sql")) == ["e.sql is empty"]
    (tmp_path / "x.sql").write_text("SET x = 1;\n")
    assert "no CREATE ROLE" in pgtools.check_globals(str(tmp_path / "x.sql"))[0]


def test_run_sql_and_params(pg_app):
    rows = pgtools.run_sql(pg_app, "ProductionDatabase",
                           "SELECT :'v'::text, NULL, '', E'a\\nb', count(*) FROM theater321.\"Ticket Sales\"",
                           params={"v": "it's \"quoted\""})
    assert rows[0][0] == "it's \"quoted\"" and rows[0][1] is None and rows[0][2] == ""
    assert rows[0][3] == "a\nb" and int(rows[0][4]) == 715
    assert "ProductionDatabase" in pgtools.list_databases(pg_app)
    with pytest.raises(pgtools.PgToolError):
        pgtools.run_sql(pg_app, "ProductionDatabase", "SELECT * FROM nope")
