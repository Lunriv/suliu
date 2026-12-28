import csv
import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from suliu import ingress
from suliu.client import Client
from suliu.ingress import IngressError, cursor_rows, submit_rows
from suliu.migrate import upgrade

from .test_postgres import db_settings, running_server
from .test_registry import FLAT, FLAT_ROW, A, model_app
from .test_sources import allow_batch, allow_submit, read, register, signed

SOURCE = str(uuid4())
ARGS = ["--source", SOURCE, "--binding-revision", "2"]


def test_cli_help_with_windows_redirect():
    result = subprocess.run(
        [sys.executable, "-B", "-m", "suliu.ingress", "--help"],
        cwd=Path(__file__).resolve().parents[1],
        env=os.environ | {"PYTHONIOENCODING": "cp1252"},
        capture_output=True,
        check=True,
    )
    assert "来源绑定版" in result.stdout.decode("utf-8")


@pytest.fixture
def sender(monkeypatch):
    client = Client("http://127.0.0.1", "opaque", "甲", "send")
    client.contract = {
        "paths": {
            "/api/v1/sources/{id}/submissions": {"post": {"operationId": "submitBatch"}}
        }
    }
    client.sent = []
    client.spec = {
        "version": "v1",
        "operations": [
            {"operation": "submit", "bindings": [{"operationId": "submitBatch"}]}
        ],
        "constraints": {"maxMembers": 3, "maxRequestBytes": 2048},
    }

    def send(operation_id, *, path, body):
        assert operation_id == "submitBatch"
        assert path == {"id": SOURCE}
        client.sent.append(body)
        expected = body.get("expectedCount")
        coverage = "unknown"
        if expected is not None:
            coverage = "complete" if expected == len(body["members"]) else "partial"
        return {"coverage": coverage}

    monkeypatch.setattr(client, "capabilities", lambda **kw: client.spec)
    monkeypatch.setattr(client, "call", send)
    monkeypatch.setattr(Client, "from_env", lambda: client)
    return client


def test_plain_csv_and_declared_paths_markers_and_types(tmp_path, sender):
    data = tmp_path / "members.csv"
    data.write_bytes(
        b"\xef\xbb\xbfs.id,n,flag,t,details,x,y,z\r\n"
        b'007,0.1000,true,2026-05-01T08:00:00+08:00,"[{""k"":1}]",,NULL,NA\r\n'
        b'" a,\r\nb ",0.0000,false,2026-05-01T00:00:00Z,[],NULL,NA,\r\n'
    )
    args = ["csv", "--file", str(data), *ARGS]
    assert ingress.main(args) == 0
    first, second = sender.sent.pop()["members"]
    assert first == {
        "s.id": "007",
        "n": "0.1000",
        "flag": "true",
        "t": FLAT_ROW["t"],
        "details": '[{"k":1}]',
        "x": "",
        "y": "NULL",
        "z": "NA",
    }
    assert second["s.id"] == " a,\r\nb "
    mapping = tmp_path / "mapping.json"
    mapping.write_text("null")
    assert ingress.main(args + ["--mapping", str(mapping)]) == 1 and not sender.sent
    mapping.write_text(
        json.dumps(
            {
                "s.id": {"path": ["origin", "raw.id"]},
                "n": {"type": "decimal"},
                "flag": {"type": "boolean"},
                "t": {"type": "instant"},
                "details": {"type": "array"},
                **{k: {"null": "NULL", "missing": "NA"} for k in "xyz"},
            }
        )
    )
    assert (
        ingress.main(args + ["--mapping", str(mapping), "--expected-count", "3"]) == 3
    )
    (body,) = sender.sent
    assert body["expectedCount"] == 3
    first, second = body["members"]
    assert first == {
        "origin": {"raw.id": "007"},
        "n": "0.1000",
        "flag": True,
        "t": FLAT_ROW["t"],
        "details": [{"k": 1}],
        "x": "",
        "y": None,
    }
    assert second["x"] is None and "y" not in second and second["z"] == ""
    assert second["flag"] is False


@pytest.mark.parametrize("kind", ["json", "jsonl"])
def test_json_preserves_occurrences_missing_and_exact_values(kind, tmp_path, sender):
    data = tmp_path / "data"
    repeated = {"a": [{"t": "雪\u2028天"}], "empty": "", "n": None}
    rows = [repeated, repeated, {"id": 9007199254740993}]
    data.write_text(
        json.dumps(rows, ensure_ascii=False)
        if kind == "json"
        else "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    assert (
        ingress.main([kind, "--file", str(data), *ARGS, "--submission-key", "original"])
        == 0
    )
    assert sender.sent == [
        {
            "bindingRevision": 2,
            "submissionKey": "original",
            "members": [repeated, repeated, {"id": "9007199254740993"}],
        }
    ]


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        ("json", '[{"列":"001"}]'),
        ("jsonl", '{"列":"001"}\r\n'),
        ("csv", "列\r\n001\r\n"),
    ],
)
def test_stdin_bounded_by_input_bytes(kind, text, sender, monkeypatch):
    args = [kind, "--file", "-", *ARGS]
    stream = io.TextIOWrapper(io.BytesIO(text.encode()), encoding="cp1252")
    monkeypatch.setattr(sys, "stdin", stream)
    assert ingress.main(args) == 0
    assert sender.sent.pop()["members"] == [{"列": "001"}]
    assert not stream.closed
    stream = io.TextIOWrapper(io.BytesIO(b" " * 5000))
    monkeypatch.setattr(sys, "stdin", stream)
    assert ingress.main(args) == 1
    assert stream.buffer.tell() == 2049 and not sender.sent


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("json", b"{}"),
        ("json", b'[{"k":{"n":1,"n":2}}]'),
        ("json", b'[{"k":0.1}]'),
        ("json", b'[{"x":NaN}]'),
        ("json", b'[{"x":"\\ud800"}]'),
        ("json", b'[{"x":"\\u0000"}]'),
        ("json", b"[{},0]"),
        ("json", b"[{}]" + b" " * 2048),
        ("jsonl", b"{}\n\n{}"),
        ("jsonl", b"{}\n\xff"),
        ("jsonl", b"{}\n{}\n{}\n{}\n"),
        ("csv", b"a,a\n"),
        ("csv", b",a\n"),
        ("csv", b"x,y\n1\n"),
        ("csv", b"x\n1\n2,3\n"),
        ("csv", b'x\n"no end'),
        ("csv", b'x\nun"quoted'),
    ],
)
def test_bad_or_oversized_file_never_sends_prefix(kind, payload, tmp_path, sender):
    data = tmp_path / "data"
    data.write_bytes(payload)
    assert ingress.main([kind, "--file", str(data), *ARGS]) == 1
    assert not sender.sent


@pytest.mark.parametrize(
    ("mapping", "row"),
    [
        ({"k": {"path": []}}, {}),
        ({"k": {"path": ["a"]}, "v": {"path": ["a", "b"]}}, {}),
        ({"k": {"path": ["a"]}, "a": {}}, {}),
        ({"k": {"null": "NA", "missing": "NA"}}, {}),
        ({"k": {"null": ""}}, {}),
        ({"k": {"typo": "text"}}, {}),
        ({"k": {}}, {"x": 1}),
        ({"k": {"type": "integer"}}, {"k": "007"}),
        ({"k": {"type": "boolean"}}, {"k": "1"}),
        ({"k": {"type": "decimal"}}, {"k": "1e2"}),
        ({"k": {"type": "instant"}}, {"k": "2026-01-01T00:00:00"}),
        ({"k": {"type": "instant"}}, {"k": "2026-01-01T00:00:00.1234567Z"}),
        ({"k": {"type": "date"}}, {"k": "2026-02-29"}),
        ({"k": {"type": "object"}}, {"k": "[]"}),
        ({"k": {"type": "array"}}, {"k": '[{"a":0,"a":1}]'}),
        (None, {"n": Decimal("1e10000000")}),
        (None, {"n": [Decimal("NaN")]}),
        (None, {"n": 0.1}),
        (None, {"b": b"abc"}),
        (None, {"t": datetime(2026, 1, 1)}),
    ],
)
def test_ambiguous_values_and_mappings_rejected(sender, mapping, row):
    with pytest.raises(IngressError):
        submit_rows(sender, SOURCE, 1, [row], mapping=mapping)
    assert not sender.sent


def test_limits_before_submission_and_no_extra_iteration(sender):
    seen = []

    def rows():
        for n in range(10):
            seen.append(n)
            yield {"n": n}

    with pytest.raises(IngressError, match="成员上限"):
        submit_rows(sender, SOURCE, 1, rows())
    assert seen == [0, 1, 2, 3] and not sender.sent
    values = [{"n": "原样"}]
    size = len(sender.encode_body({"bindingRevision": 1, "members": values}))
    sender.spec["constraints"]["maxRequestBytes"] = size - 1
    with pytest.raises(IngressError, match="字节上限"):
        submit_rows(sender, SOURCE, 1, values)
    assert not sender.sent
    sender.spec["constraints"]["maxRequestBytes"] = size
    assert submit_rows(sender, SOURCE, 1, values)["coverage"] == "unknown"
    sender.spec["constraints"]["maxRequestBytes"] = 2048
    assert (
        submit_rows(sender, SOURCE, 1, [], expected_count=0)["coverage"] == "complete"
    )
    sender.spec["operations"] = []
    seen.clear()
    with pytest.raises(IngressError, match="未发现"):
        submit_rows(sender, SOURCE, 1, rows())
    assert not seen


def test_cursor_and_mapping_iterators(sender):
    t = "2026-01-01T01:00:00.100001-03:30"

    def stream():
        yield {
            "t": datetime.fromisoformat(t),
            "a": [date(2026, 1, 1), Decimal("0.100")],
        }

    submit_rows(sender, SOURCE, 1, stream())
    assert sender.sent.pop()["members"] == [{"t": t, "a": ["2026-01-01", "0.100"]}]
    millis = "2026-05-01T08:00:00.123+08:00"
    submit_rows(sender, SOURCE, 1, [{"t": datetime.fromisoformat(millis)}])
    assert sender.sent.pop()["members"] == [{"t": millis}]
    with closing(sqlite3.connect(":memory:")) as db:
        rows = cursor_rows(db.execute("SELECT '00' AS code, NULL AS n"))
        submit_rows(sender, SOURCE, 1, rows)
        assert sender.sent.pop()["members"] == [{"code": "00", "n": None}]
        with pytest.raises(IngressError, match="列名重复"):
            submit_rows(
                sender, SOURCE, 1, cursor_rows(db.execute("SELECT 1 AS a,2 AS a"))
            )
        assert not sender.sent


def test_cursor_needs_only_dbapi_result_metadata_and_fetchone(sender):
    class Cursor:
        description = (("code", str, None, None, None, None, False),)
        remaining = iter([("007",), ("007",), None])

        def fetchone(self):
            return next(self.remaining)

    submit_rows(sender, SOURCE, 1, cursor_rows(Cursor()))
    assert sender.sent.pop()["members"] == [{"code": "007"}, {"code": "007"}]


def test_sqlite_snapshot_projection_and_missing_column(tmp_path, sender, monkeypatch):
    path = tmp_path / "source #1.db"
    monkeypatch.setenv("SULIU_SOURCE_SQLITE", str(path))
    args = ["sqlite", "--table", 'a"b', *ARGS]
    assert ingress.main(args) == 1 and not path.exists()
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE VIEW "a""b" AS SELECT \'0001\' AS "raw.id", 1.5 AS n')
    assert ingress.main(args) == 1
    mapping = tmp_path / "columns.json"
    args += ["--mapping", str(mapping)]
    mapping.write_text('{"absent":{}}')
    assert ingress.main(args) == 1 and not sender.sent
    mapping.write_text('{"raw.id":{"path":["id"]}}')
    assert ingress.main(args) == 0
    assert sender.sent.pop()["members"] == [{"id": "0001"}]


def test_database_errors_do_not_echo_config(sender, monkeypatch, capsys):
    monkeypatch.setenv("SULIU_SOURCE_POSTGRES_DSN", "invalid-option=do-not-echo")
    assert ingress.main(["postgres", "--table", "view", *ARGS]) == 1
    output = capsys.readouterr()
    assert output.err and "do-not-echo" not in output.err and not output.out
    with pytest.raises(SystemExit) as error:
        ingress.main(["postgres", "--table", "view", *ARGS, "--dsn", "do-not-echo"])
    assert error.value.code == 2
    assert "do-not-echo" not in capsys.readouterr().err
    assert not sender.sent


def test_postgres_read_only_query_and_strict_json(postgres, sender, monkeypatch):
    monkeypatch.setenv("SULIU_SOURCE_POSTGRES_DSN", postgres)
    with psycopg.connect(postgres) as db:
        db.execute("""
            CREATE VIEW probe AS
            SELECT current_setting('transaction_read_only') AS ro, '[1,null]'::jsonb AS data
        """)
        db.execute("""CREATE VIEW bad AS SELECT '{"a":1,"a":2}'::json AS data""")
        db.execute("CREATE VIEW unsupported AS SELECT 2.0::float AS n")
        db.execute("CREATE VIEW many AS SELECT generate_series(1,4) AS n")
    for table in ("bad", "unsupported", "many"):
        assert ingress.main(["postgres", "--table", table, *ARGS]) == 1
    assert not sender.sent
    assert ingress.main(["postgres", "--table", "probe", *ARGS]) == 0
    assert sender.sent.pop()["members"] == [{"ro": "on", "data": [1, None]}]


def test_cli_postgres_to_signed_source_and_replay(settings, postgres):
    upgrade(postgres)
    config = db_settings(
        settings, postgres, max_request_bytes=12000, max_response_bytes=8192
    )
    with psycopg.connect(postgres) as db:
        db.execute('CREATE SCHEMA "Raw"')
        db.execute("""
            CREATE TABLE "Raw"."Rows" (id bigint, n numeric(8,2), t timestamptz, tag text)
        """)
        db.execute(
            'INSERT INTO "Raw"."Rows" VALUES (%s,%s,%s,%s)', tuple(FLAT_ROW.values())
        )
    with running_server(config, model_app) as api:
        binding = register(api, signed(api, FLAT)[1])
        allow_submit(api, binding)
        env = os.environ | {
            "SULIU_SOURCE_POSTGRES_DSN": postgres,
            "SULIU_API_URL": str(api.base_url),
            "SULIU_API_TOKEN": "owner",
            "SULIU_DOMAIN": A.key,
            "SULIU_PURPOSE": "send",
        }

        def send(*source_args, stdin=None):
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "suliu.ingress",
                    *source_args,
                    "--source",
                    binding["source"],
                    "--binding-revision",
                    "1",
                    "--expected-count",
                    "1",
                    "--submission-key",
                    "original",
                ],
                cwd=Path(__file__).resolve().parents[1],
                check=False,
                env=env,
                input=stdin,
                capture_output=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

        original = send("postgres", "--schema", "Raw", "--table", "Rows")
        assert original["coverage"] == "complete" and original["validCount"] == 1
        paths = [(k,) for k in FLAT["fields"]]
        allow_batch(api, original, paths=paths)
        allow_batch(api, original, purpose="send")
        (member,) = read(config, original, paths).members
        assert datetime.fromisoformat(member["t"]) == datetime.fromisoformat(
            FLAT_ROW["t"]
        )
        assert member | {"t": FLAT_ROW["t"]} == FLAT_ROW
        replay = (json.dumps(member) + "\n").encode()
        assert send("jsonl", "--file", "-", stdin=replay) == original


def test_long_csv_field_matches_jsonl_and_restores_parser_limit(tmp_path, sender):
    original = csv.field_size_limit()
    text = "数" * 131_073
    data = tmp_path / "input"
    sender.spec["constraints"]["maxRequestBytes"] = 1024 * 1024
    for kind, encoded in [
        ("csv", "列名\n" + text),
        ("jsonl", json.dumps({"列名": text}, ensure_ascii=False)),
    ]:
        data.write_text(encoded, encoding="utf-8")
        assert ingress.main([kind, "--file", str(data), *ARGS]) == 0
        assert sender.sent.pop()["members"] == [{"列名": text}]
        assert csv.field_size_limit() == original
    encoded = "列名\n" + text
    data.write_bytes(encoded.encode())
    sender.spec["constraints"]["maxRequestBytes"] = len(encoded.encode())
    assert ingress.main(["csv", "--file", str(data), *ARGS]) == 1
    assert not sender.sent
    assert csv.field_size_limit() == original


def test_not_mounted_submission_stops_before_opening_source(sender):
    sender.contract["paths"].clear()

    def rows():
        raise AssertionError("不应读取来源")
        yield

    with pytest.raises(IngressError, match="批次提交能力"):
        submit_rows(sender, SOURCE, 1, rows())


def test_file_and_cursor_ingress_do_not_import_server_or_postgres():
    code = """
import sys
from suliu import Client
from suliu.ingress import cursor_rows, submit_rows
assert not {'fastapi','psycopg','psycopg_pool','minio','uvicorn'}.intersection(sys.modules)
"""
    subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
    )
