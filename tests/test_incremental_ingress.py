"""部署侧按原生复合边界恢复，显式差异与结构化声明沿同一提交接口。"""

import json
from datetime import UTC, datetime
from decimal import Decimal

import psycopg
import pytest

from suliu import Client, ingress
from suliu.ingress import (
    IngressError,
    compare_snapshots,
    cursor_rows,
    submit_cursor_page,
)
from suliu.migrate import upgrade

from .permissions import grant
from .test_ingress import ARGS, SOURCE
from .test_ingress import sender as cli_sender
from .test_postgres import db_settings, running_server
from .test_registry import model_app
from .test_sources import register, signed

sender = cli_sender


def test_cli_segment_change_roundtrip(sender, tmp_path, capsys):
    rows = tmp_path / "rows.json"
    part = tmp_path / "part.json"
    declaration = tmp_path / "change.json"
    point = {
        "mode": "manifest",
        "generation": "g",
        "partition": "p",
        "start": 0,
        "end": 2,
    }
    change = {
        "action": "patch",
        "generation": "g",
        "references": [{"sourceKey": "key", "previousRevision": 2, "revision": 3}],
    }
    members = [
        [{"path": ["meta", "x"], "value": None}, {"path": ["note"], "remove": True}]
    ]
    args = [
        "json",
        "--file",
        str(rows),
        "--segment",
        str(part),
        "--change",
        str(declaration),
        "--expected-count",
        "1",
        "--submission-key",
        "delta",
        *ARGS,
    ]
    rows.write_text(json.dumps(members))
    part.write_text(json.dumps(point))
    declaration.write_text(json.dumps(change))
    assert ingress.main(args) == 0
    (body,) = sender.sent
    assert body["members"] == members and body["segment"] == point
    assert body["change"]["references"] == change["references"]
    sender.sent.clear()
    for invalid in [
        None,
        point | {"generation": "other"},
        point | {"after": ["postgres://secret@host"]},
    ]:
        part.write_text(json.dumps(invalid))
        assert ingress.main(args) == 1
    assert "secret" not in capsys.readouterr().err
    assert not sender.sent


def test_snapshot_diff_preserves_native_structure_and_scope():
    prior = [
        {"id": "01", "value": True},
        {"id": "02", "q": Decimal("1.00")},
        {"id": "03", "v": None},
        {"id": "04", "old": "x"},
    ]
    current = [
        {"id": "01", "value": 1},
        {"q": Decimal("1.00"), "id": "02"},
        {"id": "03"},
        {"id": "05", "new": False},
    ]
    options = {"keys": ("id",), "previous_count": 4, "current_count": 4}
    result = compare_snapshots(iter(prior), iter(current), **options)
    assert result == {
        "added": current[3:],
        "changed": [(prior[0], current[0]), (prior[2], current[2])],
        "absent": prior[3:],
        "removed": [],
    }
    explicit = compare_snapshots(prior, current, authoritative=True, **options)
    assert explicit["removed"] == prior[3:] and explicit["absent"] == []
    for broken in [
        current[:2],
        current + [{}],
        current[:-1] + [current[0]],
        current[:-1] + [{}],
    ]:
        with pytest.raises(IngressError):
            compare_snapshots(prior, broken, **options)


def test_cursor_blocks_inconsistent_pages_and_recovers_ties(sender, monkeypatch):
    def wire(operation_id, *, path, params=None, body=None):
        if operation_id == "inspectSourceProgress":
            return {
                "mode": "cursor",
                "confirmedThrough": 1,
                "resumeCursor": ["s:a", "i:9"],
            }
        sender.sent.append(body)
        return {"coverage": "complete"}

    monkeypatch.setattr(sender, "call", wire)

    def send(rows, expected=1):
        return submit_cursor_page(
            sender,
            SOURCE,
            2,
            lambda start, limit: (rows, expected),
            generation="g",
            partition="p",
            keys=("t", "id"),
            submission_key="s",
        )

    for rows in [
        [],
        [{"t": "a", "id": 9}],
        [{"t": "0", "id": 12}],
        [{"t": "a", "id": "10"}],
        [{"id": 11}],
    ]:
        with pytest.raises(IngressError):
            send(rows)
    with pytest.raises(IngressError):
        send([{"t": "a", "id": 10}] * 2, 2)
    assert send([], 0) is None
    assert not sender.sent
    assert send([{"t": "a", "id": 10}])["coverage"] == "complete"
    assert sender.sent[0]["segment"]["after"] == ["s:a", "i:10"]


def test_native_text_cursor_recovers_only_gap_and_preserves_delimiters(
    sender, monkeypatch
):
    known = "2026-06-01 12:34:56 +08:00"
    last = "分区/甲:1,0 "
    fetched = []

    def wire(operation_id, *, path, params=None, body=None):
        if operation_id == "inspectSourceProgress":
            fetched.append(params)
            return {
                "mode": "cursor",
                "confirmedThrough": 11,
                "resumeCursor": ["s:" + known, "s:" + last],
                "gaps": [{"start": 11, "end": 12}],
            }
        sender.sent.append(body)
        return {"coverage": "complete"}

    def page(marker, limit):
        assert marker == (known, last) and limit == 1
        return [{"t": known, "id": last + "1"}], 1

    monkeypatch.setattr(sender, "call", wire)
    opts = {
        "generation": "g",
        "partition": "分区/甲",
        "keys": ("t", "id"),
        "submission_key": "batch",
    }
    with pytest.raises(IngressError):
        submit_cursor_page(
            sender,
            SOURCE,
            2,
            page,
            **(opts | {"generation": "host=db password=secret"}),
        )
    assert not fetched
    submit_cursor_page(sender, SOURCE, 2, page, **opts)
    assert sender.sent[0]["segment"]["after"] == ["s:" + known, "s:" + last + "1"]


def test_postgres_composite_restart_and_bound_public_client(settings, postgres):
    upgrade(postgres)
    config = db_settings(
        settings, postgres, max_request_bytes=12000, max_response_bytes=8192
    )
    descriptor = {
        "grain": "sample",
        "ordered": False,
        "fields": {
            "at": {"value": {"type": "instant", "precision": 6}},
            "seq": {"value": {"type": "integer", "minimum": 0, "maximum": 100}},
        },
    }
    with psycopg.connect(postgres) as db:
        db.execute(
            "CREATE TABLE ticks (at timestamptz,seq integer,PRIMARY KEY(at,seq))"
        )
        db.execute("""INSERT INTO ticks VALUES
            ('2026-02-01T01:00Z',1),('2026-02-01T01:00Z',2),('2026-02-01T01:00Z',3),('2026-02-01T01:01Z',1)""")
    with running_server(config, model_app) as api, psycopg.connect(postgres) as db:
        b = register(api, signed(api, descriptor)[1])
        grant(
            api,
            "source",
            b["source"],
            {"actions": ["submit", "inspect_source_progress"]},
            token="owner",
            purpose="load",
        )
        checkpoints = []

        def read_page(after, limit):
            checkpoints.append(after)
            args = after or (datetime.min.replace(tzinfo=UTC), 0)
            sql = "SELECT at,seq FROM ticks WHERE (at,seq)>(%s,%s) ORDER BY at,seq LIMIT 2"
            count = db.execute(
                "SELECT count(*) FROM (" + sql + ") page", args
            ).fetchone()[0]
            return cursor_rows(db.execute(sql, args)), count

        def run(key):
            app = Client(str(api.base_url), "owner", "A", "load")
            return submit_cursor_page(
                app,
                b["source"],
                1,
                read_page,
                generation="g",
                partition="east",
                keys=("at", "seq"),
                submission_key=key,
            )

        assert run("one")["received"] == 2
        assert run("two")["received"] == 2
        assert run("three") is None
        assert checkpoints == [
            None,
            (datetime(2026, 2, 1, 1, 0, tzinfo=UTC), 2),
            (datetime(2026, 2, 1, 1, 1, tzinfo=UTC), 1),
        ]
