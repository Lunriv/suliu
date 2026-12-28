"""结构发现只在来源侧运行，不申请读取成员。"""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import psycopg
import pytest

from suliu import ingress
from suliu.ingress import IngressError


def test_sqlite_discovery_and_view_description(tmp_path, monkeypatch):
    path = tmp_path / "local.db"
    with closing(sqlite3.connect(path)) as c:
        c.executescript(
            """
            CREATE TABLE "t.1" ("key id" TEXT, v NUMERIC NOT NULL);
            INSERT INTO "t.1" VALUES ('sensitive payload', '52.8');
            CREATE VIEW "d" AS SELECT "key id", v, 1 / 0 AS unknown FROM "t.1";
            """
        )
    monkeypatch.setenv("SULIU_SOURCE_SQLITE", str(path))
    assert ingress.discover("sqlite") == [
        {"objectKey": "d", "kind": "view"},
        {"objectKey": "t.1", "kind": "table"},
    ]
    view = ingress.describe_table("sqlite", "d", "ns", "alias")
    body = view.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert body["coverage"] == "complete"
    assert body["kind"] == "view"
    assert body["objectKey"] == "alias" and "nativeId" not in body
    assert [f["path"] for f in body["fields"]] == [["key id"], ["v"], ["unknown"]]
    assert body["fields"][2]["nativeType"] == "undeclared"
    assert "type" not in body["fields"][1]
    assert "sensitive payload" not in str(body) and str(path) not in str(body)
    with pytest.raises(IngressError):
        ingress.describe_table("sqlite", "no-such-table", "ns", "alias")
    out = subprocess.run(
        [sys.executable, "-B", "-m", "suliu.ingress", "discover", "sqlite"],
        check=True,
        capture_output=True,
        env={k: v for k, v in os.environ.items() if not k.startswith("SULIU_API")},
    )
    assert json.loads(out.stdout) == ingress.discover("sqlite")


def test_postgres_only_describes_catalog(postgres, monkeypatch):
    with psycopg.connect(postgres) as c:
        c.execute('CREATE SCHEMA "S weird"')
        c.execute(
            'CREATE TABLE "S weird"."a.b" ("k" bigint PRIMARY KEY, d numeric(14,3), b jsonb)'
        )
        c.execute('CREATE VIEW "S weird".vx AS SELECT 1/0 AS "x"')
        c.execute("CREATE TABLE other(x int)")
    monkeypatch.setenv("SULIU_SOURCE_POSTGRES_DSN", postgres)
    assert ingress.discover("postgres", schema="S weird") == [
        {"objectKey": "a.b", "kind": "table"},
        {"objectKey": "vx", "kind": "view"},
    ]
    assert (
        ingress.describe_table("postgres", "vx", "ns", "alias", schema="S weird")
        .fields[0]
        .type
        == "integer"
    )
    description = ingress.describe_table(
        "postgres", "a.b", "ns", "source", schema="S weird"
    )
    k, d, b = description.fields
    assert not k.nullable and k.type == "integer"
    assert d.native_type == "numeric(14,3)" and d.type == "decimal"
    assert (d.precision, d.scale) == (14, 3)
    assert b.native_type == "jsonb" and b.type is None
    assert "S weird" not in str(description)
    with pytest.raises(IngressError):
        ingress.describe_table("postgres", "a.b", "ns", "alias", schema="wrong")


def test_structure_files_are_explicit_and_do_not_sample_csv(tmp_path):
    path = tmp_path / "local.csv"
    path.write_bytes(b'\xef\xbb\xbf"a.b","q\nx"\r\ninvalid,body,extra\n')
    proposal = ingress.describe_csv(path, "ns", "file")
    assert [f.path for f in proposal.fields] == [("a.b",), ("q\nx",)]
    assert all(f.type is None for f in proposal.fields)
    assert str(path) not in str(proposal)
    path.write_bytes(b"x,x\n")
    with pytest.raises(IngressError):
        ingress.describe_csv(path, "ns", "file")


def test_observation_sender_cannot_add_private_material(monkeypatch, tmp_path, capsys):
    from suliu import Client

    client = Client("http://127.0.0.1", "opaque", "any", "observe")
    monkeypatch.setattr(Client, "from_env", lambda: client)
    client.contract = {
        "paths": {
            "/api/v1/schema-observations": {
                "post": {"operationId": "recordSchemaObservation"}
            }
        }
    }
    observed = []
    spec = {
        "version": "v1",
        "operations": [
            {
                "operation": "manage_source_metadata",
                "bindings": [{"operationId": "recordSchemaObservation"}],
            }
        ],
        "constraints": {"maxMembers": 2, "maxRequestBytes": 4096},
    }
    client.capabilities = lambda **_: spec
    client.call = lambda operation, **params: (
        observed.append((operation, params)) or {"observationRef": "new"}
    )
    path = tmp_path / "manifest.json"
    observation = {
        "namespace": "feed",
        "objectKey": "alias",
        "kind": "manifest",
        "observedAt": "2026-01-01T00:00:00Z",
        "coverage": "partial",
        "fields": [{"path": ["n", "id"], "nativeType": "raw"}],
    }
    path.write_text(json.dumps(observation | {"password": "local-only"}))
    args = ["observe", "json", "--file", str(path)]
    assert ingress.main(args) == 1 and not observed
    assert "local-only" not in capsys.readouterr().err
    path.write_text(json.dumps(observation))
    assert ingress.main(args) == 0
    operation, params = observed.pop()
    assert operation == "recordSchemaObservation"
    assert params["body"]["observation"]["fields"] == observation["fields"]
    assert str(path) not in str(params)
    spec["operations"] = []
    assert ingress.main(args) == 1 and not observed
