"""07.2 真实载体迁移、组合读取与局部修订的存储交接。"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from psycopg import sql

from suliu import datasets, ingestion, storage
from suliu.computation.postgres import observe
from suliu.governance.policy import Permissions
from suliu.model.registry import resolve_model

from . import test_adoption as a
from . import test_corrections as c
from . import test_governance as g
from . import test_managed as m
from . import test_quality as q
from .test_lineage import trace
from .test_registry import A
from .test_service import get, query
from .test_sources import submit

base_db = a.base_db
db = a.db
client = g.client


def future(minutes=20):
    return datetime.now(UTC) + timedelta(minutes=minutes)


def assemble(tx, content):
    parent, revision, _, _ = storage.content_target(tx, A, content)
    target = storage.dataset(tx, A, parent)
    model = resolve_model(tx, A, revision=revision)
    parts = storage.composition(tx, content)
    items, membership = datasets._inputs(tx, A, content, parts, adopting=False)
    grants, models = datasets._authorize_parts(
        tx,
        g.ctx(),
        model,
        items,
        parts,
        datasets.Target(kind="dataset", ref=parent),
        False,
        membership,
    )
    return datasets._compose(
        tx,
        g.ctx(),
        items,
        models,
        grants,
        parts,
        model,
        datasets.Requirements.model_validate(target.rules),
        12,
        content,
    )


def test_real_migration_positions_provenance_and_restrictions(client, db):
    end = future()
    x, y, s, t, first, grant, _ = m.setup(client, db, copy_until=end.isoformat())
    content = UUID(first["content"])
    decision = UUID(first["decision"])
    body = m.request(client, x)
    fixed_request = m.request(client, str(content), "content")

    def run(extra):
        return query(client, body | extra, token="viewer")

    previous = [run(p)["result"] for p in ({}, {"distinct": True}, {"limit": 2})]
    with db.transaction() as tx:
        before = assemble(tx, content)
        original = storage.physical_locations(tx, before)
        moved = storage.relocate_submission(tx, UUID(s), decision, order=(2, 0, 1))
        assert storage.physical_locations(tx, before) == original
        storage.activate_representation(tx, moved)
        assert storage.physical_locations(tx, before)[0] == [
            (moved.id, 1),
            (moved.id, 2),
        ]
        assert storage.read_material(tx, UUID(s), (0, 2))[2]["v"] == "c"
        assert storage.open_read(tx, before, (("v",),), 4).positions == (0, 1, 2, 3)
        staged = storage.prepare_copy(
            tx, before, content, set(range(4)), decision, end, order=(3, 1, 0, 2)
        )
        assert staged.count == 4 and staged.payload_bytes and len(staged.digest) == 32
        assert storage.physical_locations(tx, before)[0][0] == (moved.id, 1)
        old = storage.open_relation(tx, before, (("v",),), ())
        storage.activate_representation(tx, staged)
        assert storage.physical_locations(tx, before) == [
            [(staged.id, 2), (staged.id, 1)],
            [(staged.id, 3), (staged.id, 0)],
        ]
        assert tx.execute(
            old.query + sql.SQL(" SELECT f0 FROM scan ORDER BY position"), old.params
        ).fetchall() == [(v,) for v in "abbd"]
        assert storage.locate(before, 2)[1] == 0 and storage.locate(before, 2)[
            0
        ].submission == UUID(t)
        assert storage.current_selections(tx, UUID(x))[""][0] == UUID(
            first["selection"]
        )
        # 模拟一个原位置不可用，独立版仍可重读，同时原提交不再能被直接取用。
        tx.execute(
            "UPDATE storage.representation SET layout='offline' WHERE submission_id=%s",
            (t,),
        )
    assert [
        run(p)["result"] for p in ({}, {"distinct": True}, {"limit": 2})
    ] == previous
    delivered = query(client, m.request(client, x) | {"distinct": True}, token="viewer")
    detail = trace(client, delivered["deliveryRef"], "delivery")["items"][0]
    assert [p["submission"] for p in detail["contributions"]] == [s, t]
    assert list(detail["duplicateGroups"].values()) == [[1, 2]]
    assert str(staged.id) not in str(delivered)
    with db.transaction() as tx:
        ref = tx.execute(
            "SELECT id FROM governance.grant_record WHERE content_id=%s", (content,)
        ).fetchone()[0]
    g.change(client, str(ref), m.TARGET | {"positions": [0, 3]})
    assert query(client, fixed_request, token="viewer")["result"] == [
        {"out": "a"},
        {"out": "d"},
    ]
    g.change(
        client,
        grant,
        {
            "actions": ["process"],
            "includeIn": [x],
            "read": [["v"], ["gate"]],
            "recipient": "viewer",
            "disclose": m.VALUE,
            "internal": [m.QUALIFIER],
        },
    )
    query(client, body, 403, "viewer")
    assert not get(
        client,
        "capabilities",
        kind="dataset",
        target=x,
        token="viewer",
        operation="query",
    )["operations"]
    assert query(client, m.request(client, y), token="viewer")["result"] == [
        {"out": "b"}
    ]


def test_authorized_copy_only_when_needed_and_partition_offsets(client, db):
    binding, model = a.setup(client, db)
    s = a.submit_values(client, binding, "abc")
    t = a.submit_values(client, binding, "de")
    x, base = a.create(
        client,
        model,
        partitions=["one", "two"],
        rules={"retainUntil": future(10).isoformat()},
    )
    a.permit(
        client,
        s,
        x,
        recipient="viewer",
        disclose=m.VALUE,
        referenceUntil=future().isoformat(),
    )
    a.permit(
        client,
        t,
        x,
        recipient="viewer",
        disclose=m.VALUE,
        copyUntil=future().isoformat(),
    )
    g.grant(
        client,
        "dataset",
        x,
        m.TARGET
        | {"processor": {"subject": "user", "actor": "user", "role": "member"}},
        token="viewer",
    )
    first = a.adopt(client, x, base | {"scopeKey": "one"}, a.part(s, positions=[2]))
    second = a.adopt(
        client,
        x,
        base | {"scopeKey": "two"},
        a.part(t, positions=[1, 0]),
        a.part(s, 1, [0, 1]),
    )
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT content_id,logical_positions FROM storage.representation WHERE content_id IS NOT NULL"
        ).fetchall() == [(UUID(second["content"]), [0, 1])]
        assert tx.execute(
            "SELECT logical_start,physical_start,member_count FROM storage.part"
        ).fetchall() == [(2, 0, 2)]
        tx.execute(
            "UPDATE storage.representation SET layout='withdrawn' WHERE submission_id=%s",
            (t,),
        )
    body = m.request(client, x)
    assert query(client, body, token="viewer")["result"] == [
        {"out": v} for v in "cedab"
    ]
    changed = a.change(client, x, base, {"independent": True})
    assert (
        a.adopt(
            client,
            x,
            changed
            | {
                "expectedSelection": first["selection"],
                "scopeKey": "one",
                "content": first["content"],
            },
            status=409,
        )["reason"]
        == "independent_copy_required"
    )


def test_patch_candidate_reuses_rows_and_quality_positions(client, db):
    binding, x, first = q.correction_base(
        client,
        db,
        copyUntil=future(25).isoformat(),
        referenceUntil=future(35).isoformat(),
    )
    patch = c.send(
        client,
        binding,
        "patch",
        [[{"path": ["code"], "value": "a"}, {"path": ["items"], "value": [4, 2]}]],
        [c.identity("j", 2, 1)],
    )["submission"]
    q.consent(client, patch, x, "patch", copyUntil=future(35).isoformat())
    with db.transaction() as tx:
        tx.execute("SAVEPOINT preview")
        item = ingestion.get_submission(tx, A, UUID(patch))
        assessment = datasets.assess_in(tx, g.ctx(), UUID(x), item, 12, quality=True)
        assert assessment.quality.plan.inspect == {0: "eligibility"}
        prior = assessment.base
        part = prior.parts[0]
        old = storage.physical_locations(tx, prior)[0]
        # 02.3 的存储交接边界。只固定候选位置，不写选择或放行失败的候选。
        piece = replace(part, positions=(1, 0))
        staged = storage.compose_slice((piece,), target=prior.model, max_members=12)
        content = storage.store_revision(
            tx,
            storage.dataset(tx, A, UUID(x)),
            "",
            prior.content,
            staged,
            (storage.SourcePart("base", 0, part.submission, piece.positions),),
        )
        fixed = replace(staged, content=content)
        with pytest.raises(storage.ReadError, match="independent_copy_required"):
            datasets.prepare_changes(
                tx, assessment, content, assessment.audit_ref, future(30)
            )
        candidate = datasets.prepare_changes(
            tx, assessment, content, assessment.audit_ref, future()
        )
        storage.activate_representation(tx, candidate)
        assert storage.physical_locations(tx, fixed) == [[(candidate.id, 0), old[0]]]
        assert tx.execute(
            "SELECT count(*) FROM storage.member WHERE representation_id=%s",
            (candidate.id,),
        ).fetchone() == (1,)
        assert tx.execute(
            "SELECT representation_id FROM storage.part WHERE carrier_id=%s",
            (old[0][0],),
        ).fetchone() == (candidate.id,)
        paths = (("code",), ("items",), ("meta",))
        assert storage.open_read(tx, fixed, paths, 12).members == [
            {"code": "a", "items": [4, 2], "meta": {"label": "bad", "unit": "u"}},
            c.row("a"),
        ]
        assert storage.open_read(tx, prior, paths, 12).members[1]["code"] == "b"
        tx.execute(
            "UPDATE storage.representation SET layout='unavailable' WHERE id=%s",
            (old[0][0],),
        )
        with pytest.raises(storage.ReadError, match="representation_incomplete"):
            storage.open_read(tx, fixed, paths, 12)
        selected = storage.subset(fixed, set(assessment.quality.plan.inspect))
        rule = assessment.quality.plan.prior.rule
        assert observe(tx, selected, (), rule.predicate, rule.eligibility) == ["failed"]
        assert storage.current_selections(tx, UUID(x))[""][0] == UUID(
            first["selection"]
        )
        assert not tx.execute(
            "SELECT 1 FROM storage.adoption WHERE revision_id=%s", (content,)
        ).fetchone()
        tx.execute("ROLLBACK TO SAVEPOINT preview")


def test_independent_copy_verification_and_reuse(client, db, monkeypatch):
    descriptor = {
        "grain": "entry",
        "ordered": True,
        "fields": {
            "d": {"value": {"type": "decimal", "precision": 14, "scale": 3}},
            "extra": {"required": False, "nullable": True, "value": {"type": "text"}},
        },
    }
    binding, model = a.setup(client, db, descriptor)
    rows = [{"d": "1.125"}, {"d": "2.000", "extra": None}, {"d": "1.125", "extra": "x"}]
    s = submit(client, binding, rows, count=3)["submission"]
    x, base = a.create(client, model)
    a.permit(client, s, x, read=[["d"], ["extra"]], copyUntil=future().isoformat())
    first = a.adopt(client, x, base, a.part(s))
    content = UUID(first["content"])
    candidate = base | {
        "expectedSelection": first["selection"],
        "content": first["content"],
    }
    too_long = a.change(
        client,
        x,
        candidate,
        {"independent": True, "retainUntil": future(30).isoformat()},
    )
    assert (
        a.adopt(client, x, too_long, status=409)["reason"]
        == "independent_copy_required"
    )
    candidate = a.change(client, x, too_long, {"independent": True})
    write = storage._write_members
    for corruption in (
        lambda r: r[1:],
        lambda r: list(reversed(r)),
        lambda r: [r[0] | {"d": "1.120"}, *r[1:]],
        lambda r: [r[0] | {"extra": None}, *r[1:]],
    ):
        with monkeypatch.context() as patch:
            patch.setattr(
                storage,
                "_write_members",
                lambda tx, ref, data, corrupt=corruption: write(tx, ref, corrupt(data)),
            )
            assert (
                a.adopt(client, x, candidate, status=409)["reason"]
                == "representation_incomplete"
            )
        with db.transaction() as tx:
            assert tx.execute(
                "SELECT count(*) FROM storage.representation WHERE content_id=%s",
                (content,),
            ).fetchone() == (0,)
            assert storage.current_selections(tx, UUID(x))[""][0] == UUID(
                first["selection"]
            )
    success = a.adopt(client, x, candidate)
    same = a.adopt(client, x, candidate | {"expectedSelection": success["selection"]})
    assert success["content"] == same["content"] == first["content"]
    with db.transaction() as tx:
        fixed = assemble(tx, content)
        assert storage.open_read(tx, fixed, (("d",), ("extra",)), 4).members == rows
        (ref,) = tx.execute(
            "SELECT id FROM storage.representation WHERE content_id=%s", (content,)
        ).fetchall()
        tx.execute(
            "DELETE FROM storage.member WHERE representation_id=%s AND position=2", ref
        )
        with pytest.raises(storage.ReadError, match="representation_incomplete"):
            storage.open_read(tx, fixed, (("d",),), 1)
        tx.execute(
            "UPDATE storage.representation SET layout='unavailable' WHERE id=%s", ref
        )
        with pytest.raises(storage.ReadError, match="representation_unavailable"):
            storage.open_read(tx, fixed, (("d",),), 1)


def test_reference_only_grant_cannot_be_extended():
    baseline = Permissions.model_validate(
        a.PERMIT | {"includeIn": [str(uuid4())], "referenceUntil": future()}
    )
    short = baseline.model_copy(update={"copy_until": future(3)})
    assert not short.narrows(baseline)
    assert baseline.narrows(short)
    assert not short.model_copy(update={"copy_until": future()}).narrows(short)
