"""02.3 真实提交、受控修订采用、旧版重读与交接证据。"""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copyfile
from uuid import UUID

import psycopg
import pytest

from suliu import datasets, storage
from suliu.migrate import MIGRATIONS, upgrade

from . import conftest
from . import test_adoption as a
from . import test_corrections as c
from . import test_governance as g
from . import test_managed as m
from . import test_quality as q
from .test_adoption_upgrade import copy_history
from .test_lineage import authorize, stop, trace
from .test_service import query

legacy_db = conftest.postgres
base_db = a.base_db
db = a.db
client = g.client
LABEL = ["meta", "label"]
TARGET = m.TARGET | {
    "read": c.FIELDS,
    "project": c.FIELDS,
    "describe": c.FIELDS,
    "disclose": c.FIELDS,
    "processor": {"actor": "user", "subject": "user", "role": "member"},
}


def permit(client, ref, x, action, *others, copy=True, fields=c.FIELDS):
    end = (datetime.now(UTC) + timedelta(minutes=40)).isoformat()
    return a.permit(
        client,
        ref,
        x,
        *others,
        read=fields,
        actions=["process", "receipt", "assess"],
        describe=fields,
        disclose=fields,
        recipient="viewer",
        corrections=[action],
        allowPartial=True,
        referenceUntil=end,
        copyUntil=end if copy else None,
    )


def adopt(client, x, base, prev, ref, status=201):
    return a.adopt(
        client,
        x,
        base
        | {"expectedSelection": prev["selection"] if prev else None, "correction": ref},
        status=status,
    )


def issue(client, ref, paths, kind="dataset"):
    return m.request(client, ref, kind) | {
        "projection": [{"path": path, "key": f"v{i}"} for i, path in enumerate(paths)]
    }


def test_patch_chain_fields_withdrawal_and_quality(client, db):
    binding, x, base = c.setup(client, db)
    rule = {
        "quality": {
            "purpose": "use",
            "predicate": {"path": LABEL, "op": "missing"},
            "minimumPercent": 0,
            "acceptLowerBound": True,
        }
    }
    base = a.change(client, x, base, rule)
    original = c.send(
        client,
        binding,
        "append",
        [c.row("a"), c.row("b")],
        [c.identity("k"), c.identity("j")],
    )["submission"]
    permit(client, original, x, "append")
    first = a.adopt(client, x, base, a.part(original))
    authorize(client)
    g.grant(client, "dataset", x, TARGET, token="viewer")
    g.grant(client, "content", first["content"], TARGET, token="viewer")
    old = issue(client, first["content"], [LABEL], "content")
    assert query(client, old, token="viewer")["result"] == [{"v0": "old"}] * 2
    patch = c.send(
        client,
        binding,
        "patch",
        [[{"path": LABEL, "value": None}]],
        [c.identity("k", 2, 1)],
    )["submission"]
    permit(client, patch, x, "patch", fields=[LABEL])
    second = adopt(client, x, base, first, patch)
    assert q.proof(db, second)["rechecked"] == 1
    assert query(client, issue(client, x, [LABEL, ["code"]]), token="viewer")[
        "result"
    ] == [{"v0": None, "v1": "a"}, {"v0": "old", "v1": "b"}]
    assert adopt(client, x, base, first, patch, 409)["reason"] == "selection_conflict"
    patch2 = c.send(
        client,
        binding,
        "patch",
        [[{"path": LABEL, "remove": True}]],
        [c.identity("k", 3, 2)],
    )["submission"]
    permit(client, patch2, x, "patch", fields=[LABEL])
    third = adopt(client, x, base, second, patch2)
    assert q.proof(db, third)["passed"] == 1
    body = issue(client, x, [LABEL, ["code"]])
    reply = query(client, body, token="viewer")
    assert reply["result"] == [{"v1": "a"}, {"v0": "old", "v1": "b"}]
    details = trace(client, reply["deliveryRef"], "delivery")["items"][0][
        "contributions"
    ]
    assert {d["submission"] for d in details} == {original, patch2}
    assert not trace(client, patch, scope={"path": ["code"]})["matched"]
    stop(client, original, {"position": 0, "path": LABEL})
    query(client, old, 403, "viewer")
    assert query(client, body, token="viewer")["result"] == reply["result"]
    stop(client, patch2, {"path": LABEL})
    query(client, body, 403, "viewer")
    assert query(client, issue(client, x, [["code"]]), token="viewer")["result"] == [
        {"v0": "a"},
        {"v0": "b"},
    ]


def test_four_actions_partial_atomic_and_empty(client, db):
    binding, x, base = c.setup(client, db)
    base = a.change(client, x, base, {"allowPartial": True})
    first_ref = c.send(client, binding, "append", [c.row("a")], [c.identity("k")])[
        "submission"
    ]
    permit(client, first_ref, x, "append")
    first = adopt(client, x, base, None, first_ref)
    g.grant(client, "dataset", x, TARGET | {"allowPartial": True}, token="viewer")
    more = c.send(
        client,
        binding,
        "append",
        [c.row("a"), c.row("b")],
        [c.identity("k", 2), c.identity("j")],
    )["submission"]
    permit(client, more, x, "append")
    second = adopt(client, x, base, first, more)
    assert second["pendingPositions"] == [0] and second["memberCount"] == 2
    remove = c.send(client, binding, "remove", [{}], [c.identity("k", 3, 1)])[
        "submission"
    ]
    permit(client, remove, x, "remove")
    third = adopt(client, x, base, second, remove)
    assert query(client, issue(client, x, [["code"]]), token="viewer")["result"] == [
        {"v0": "b"}
    ]

    def replace(values, expected):
        ref = c.send(
            client,
            binding,
            "replace",
            [c.row(v) for v in values],
            [c.identity(v) for v in values],
            complete=True,
            validFrom=c.DATE,
            expected=expected,
        )["submission"]
        permit(client, ref, x, "replace")
        return ref

    fourth = adopt(client, x, base, third, replace("cd", 2))
    assert fourth["memberCount"] == 2
    assert (
        adopt(client, x, base, fourth, replace("", None), 409)["reason"]
        == "correction_unresolved"
    )
    empty = adopt(client, x, base, fourth, replace("", 0))
    assert (
        empty["memberCount"] == 0
        and not query(client, issue(client, x, [["code"]]), token="viewer")["result"]
    )


def test_authoritative_snapshot_can_initialize_and_replace_by_source_identity(
    client, db
):
    binding, x, base = c.setup(client, db)
    g.grant(client, "dataset", x, TARGET, token="viewer")

    def snapshot(values, refs, **meta):
        ref = c.send(
            client,
            binding,
            "replace",
            [c.row(v) for v in values],
            refs,
            complete=True,
            **meta,
        )["submission"]
        permit(client, ref, x, "replace")
        return ref

    initial = snapshot(["a", "b"], [c.identity("u"), c.identity("v")], validFrom=c.DATE)
    assert (
        a.adopt(client, x, base, a.part(initial), status=409)["reason"]
        == "correction_required"
    )
    first = adopt(client, x, base, None, initial)
    assert first["memberCount"] == 2
    revision = snapshot(
        ["c", "d"],
        [c.identity("v", 2, 1), c.identity("w")],
        validFrom="2025-01-01T00:00:00Z",
        baseContent=first["content"],
    )
    second = adopt(client, x, base, first, revision)
    assert second["memberCount"] == 2 and second["selection"] != first["selection"]
    request = issue(client, x, [["code"]])
    assert query(client, request, token="viewer")["result"] == [
        {"v0": "c"},
        {"v0": "d"},
    ]


def test_source_time_and_two_independent_targets(client, db):
    binding, x, base = c.setup(client, db)
    y, other = a.create(client, base["modelRevision"], "other")

    def stamp(n):
        return (datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=n)).isoformat()

    def send(action, rev, start, end):
        value = str(rev)
        rows = (
            [c.row(value)]
            if action == "append"
            else [[{"path": ["code"], "value": value}]]
        )
        ref = c.send(
            client,
            binding,
            action,
            rows,
            [c.identity("k", rev, rev - 1 or None)],
            validFrom=stamp(start),
            validUntil=stamp(end),
        )["submission"]
        permit(client, ref, x, action, y)
        return ref

    origin = send("append", 1, 0, 100)
    one = a.adopt(client, x, base, a.part(origin))
    peer = a.adopt(client, y, other, a.part(origin))
    b = send("patch", 2, 30, 60)
    two = adopt(client, x, base, one, b)
    stale = c.send(
        client,
        binding,
        "patch",
        [[{"path": ["code"], "value": "stale"}]],
        [c.identity("k", 4, 1)],
        validFrom=stamp(40),
        validUntil=stamp(60),
    )["submission"]
    permit(client, stale, y, "patch")
    assert adopt(client, y, other, peer, stale, 409)["reason"] == "revision_dispute"
    peer = adopt(client, y, other, peer, b)
    last = send("patch", 3, 50, 80)
    three = adopt(client, x, base, two, last)

    def periods():
        with db.transaction() as tx:
            return tx.execute("""SELECT r.revision,lower(p.valid),upper(p.valid),p.known_from,p.known_until
                FROM ingestion.source_period p JOIN ingestion.source_revision r ON r.id=p.revision_id
                ORDER BY p.known_from,lower(p.valid)""").fetchall()

    history = periods()
    assert [
        (n, l.isoformat(), u.isoformat()) for n, l, u, _, k in history if k is None
    ] == [
        (1, stamp(0), stamp(30)),
        (2, stamp(30), stamp(50)),
        (3, stamp(50), stamp(80)),
        (1, stamp(80), stamp(100)),
    ]
    assert [
        n for n, l, u, _, _ in history if l <= datetime.fromisoformat(stamp(55)) < u
    ] == [1, 2, 3]
    with db.transaction() as tx:
        assert storage.current_selections(tx, UUID(y))[""][1] == UUID(peer["content"])
        assert storage.current_selections(tx, UUID(x))[""][1] == UUID(three["content"])
    latest = adopt(client, y, other, peer, last)
    assert periods() == history
    restored = a.adopt(
        client,
        y,
        other | {"expectedSelection": latest["selection"], "content": peer["content"]},
    )
    assert restored["content"] == peer["content"]
    g.grant(client, "dataset", y, TARGET, token="viewer")
    assert query(client, issue(client, y, [["code"], LABEL]), token="viewer")[
        "result"
    ] == [{"v0": "2", "v1": "old"}]
    assert periods() == history


def test_rejection_and_rollback_after_selection(client, db):
    binding, x, base = c.setup(client, db)
    base = a.change(
        client,
        x,
        base,
        {"quality": {"purpose": "use", "predicate": {"path": ["code"], "value": "a"}}},
    )
    ref = c.send(
        client, binding, "append", [c.row("a")], [c.identity("k")], validFrom=c.DATE
    )["submission"]
    permit(client, ref, x, "append")
    first = a.adopt(client, x, base, a.part(ref))

    def patch(revision, path, value, copy=True, **extra):
        ref = c.send(
            client,
            binding,
            "patch",
            [[{"path": path, "value": value}]],
            [c.identity("k", revision, 1)],
            validFrom=c.DATE,
            **extra,
        )["submission"]
        permit(client, ref, x, "patch", copy=copy)
        return ref

    stale = patch(2, LABEL, None, baseContent=x)
    assert (
        adopt(client, x, base, first, stale, 409)["reason"] == "correction_unresolved"
    )
    bad = patch(3, ["code"], "bad")
    assert adopt(client, x, base, first, bad, 409)["reason"] == "quality_failed"
    no_copy = patch(4, LABEL, None, copy=False)
    assert (
        adopt(client, x, base, first, no_copy, 409)["reason"]
        == "independent_copy_required"
    )
    good = patch(5, LABEL, None)
    tables = (
        "storage.revision",
        "storage.adoption",
        "storage.source_part",
        "storage.part",
        "storage.member",
        "storage.representation",
        "ingestion.recognition",
        "ingestion.source_period",
        "governance.judgment",
        "governance.audit",
    )

    def snapshot():
        with db.transaction() as tx:
            return [
                tx.execute("SELECT count(*) FROM " + name).fetchone()[0]
                for name in tables
            ]

    before = snapshot()

    def fail(result):
        assert result.selection and result.judgment
        raise RuntimeError("receipt rejected")

    with pytest.raises(RuntimeError, match="receipt rejected"):
        datasets.Datasets(db, g.ctx(), fail).adopt(
            UUID(x),
            datasets.Candidate.model_validate(
                base | {"expectedSelection": first["selection"], "correction": good}
            ),
        )
    assert snapshot() == before
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM ingestion.submission WHERE id=%s", (good,)
        ).fetchone() == (1,)
        assert tx.execute(
            "SELECT known_until FROM ingestion.source_period"
        ).fetchall() == [(None,)]
    chosen = adopt(client, x, base, first, good)
    assert q.proof(db, chosen)["rechecked"] == 0
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM storage.member m JOIN storage.representation r ON m.representation_id=r.id WHERE content_id=%s",
            (chosen["content"],),
        ).fetchone() == (1,)


def test_occurrence_order_and_workbench(db):
    with a.running_server(db.settings, a.service_app) as api:
        binding, x, base = c.setup(
            api, db, c.POLICY | {"identity": "occurrence"}, c.DESC | {"ordered": True}
        )
        old = c.send(api, binding, "append", [c.row("a"), c.row("a")])["submission"]
        permit(api, old, x, "append")
        first = a.adopt(api, x, base, a.part(old, positions=[1, 0]))
        patch = c.send(
            api,
            binding,
            "patch",
            [[{"path": ["code"], "value": "b"}]],
            [{"position": 1}],
            baseContent=first["content"],
        )["submission"]
        permit(api, patch, x, "patch")
        run = subprocess.run(
            [
                "node",
                str(Path(__file__).parents[1] / "workbench/tests/corrections.cjs"),
            ],
            input=json.dumps(
                {
                    "base": str(api.base_url).rstrip("/"),
                    "x": x,
                    "ref": patch,
                    "adoption": {
                        "previous": first["selection"],
                        "model": base["modelRevision"],
                        "requirement": base["requirement"],
                    },
                }
            ),
            check=False,
            capture_output=True,
            timeout=60,
            text=True,
            encoding="utf8",
        )
        assert run.returncode == 0, run.stderr
        g.grant(api, "dataset", x, TARGET, token="viewer")
        assert query(api, issue(api, x, [["code"]]), token="viewer")["result"] == [
            {"v0": "a"},
            {"v0": "b"},
        ]
        with db.transaction() as tx:
            second, version, _ = storage.current_selections(tx, UUID(x))[""]
        remove = c.send(
            api, binding, "remove", [{}], [{"position": 0}], baseContent=str(version)
        )["submission"]
        permit(api, remove, x, "remove")
        assert (
            adopt(api, x, base, {"selection": str(second)}, remove)["memberCount"] == 1
        )
        assert query(api, issue(api, x, [["code"]]), token="viewer")["result"] == [
            {"v0": "b"}
        ]


def test_upgrade_seed_preserves_only_adopted_occurrences(
    client, db, legacy_db, tmp_path
):
    binding, x, base = c.setup(client, db)
    y, other = a.create(client, base["modelRevision"], "second")
    ref = c.send(
        client,
        binding,
        "append",
        [c.row(k) for k in "abc"],
        [c.identity(k) for k in "abc"],
        validFrom=c.DATE,
    )["submission"]
    permit(client, ref, x, "append", y)
    a.adopt(client, x, base, a.part(ref, positions=[2, 0]))
    a.adopt(client, y, other, a.part(ref, positions=[0]))
    for script in sorted(MIGRATIONS.glob("*.sql"))[:11]:
        copyfile(script, tmp_path / script.name)
    assert len(upgrade(legacy_db, tmp_path)) == 11
    copy_history(db, legacy_db, managed=True)
    assert upgrade(legacy_db)[0] == "0012_correction_adoption.sql"
    assert not upgrade(legacy_db)
    with psycopg.connect(legacy_db) as conn:
        assert (
            conn.execute("""SELECT r.object_key,lower(p.valid),k.known_at=(SELECT min(effective_at) FROM storage.adoption)
            FROM ingestion.source_period p JOIN ingestion.source_revision r ON p.revision_id=r.id
            JOIN ingestion.recognition k ON k.id=p.known_from ORDER BY r.object_key""").fetchall()
            == [(key, datetime.fromisoformat(c.DATE), True) for key in "ac"]
        )
        assert conn.execute(
            "SELECT count(*) FROM ingestion.recognition"
        ).fetchone() == (1,)


def test_independent_revision_shares_unchanged_physical_rows(client, db):
    binding, x, base = c.setup(client, db)
    base = a.change(client, x, base, {"independent": True})
    seed = c.send(
        client,
        binding,
        "append",
        [c.row(k) for k in "abc"],
        [c.identity(k) for k in "abc"],
    )["submission"]
    permit(client, seed, x, "append")
    first = a.adopt(client, x, base, a.part(seed))
    patch = c.send(
        client,
        binding,
        "patch",
        [[{"path": ["code"], "value": "new"}]],
        [c.identity("b", 2, 1)],
    )["submission"]
    permit(client, patch, x, "patch")
    second = adopt(client, x, base, first, patch)
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT r.logical_positions,p.logical_start,p.member_count,p.physical_start
            FROM storage.representation r JOIN storage.part p ON p.representation_id=r.id
            JOIN storage.representation old ON old.id=p.carrier_id
            WHERE r.content_id=%s AND old.content_id=%s ORDER BY p.logical_start""",
            (second["content"], first["content"]),
        ).fetchall() == [([0], 1, 1, 0), ([0], 2, 1, 2)]
    g.grant(client, "dataset", x, TARGET, token="viewer")
    assert sorted(
        r["v0"]
        for r in query(client, issue(client, x, [["code"]]), token="viewer")["result"]
    ) == ["a", "c", "new"]
