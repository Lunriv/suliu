"""01A 只在同一用例事务内组合获准输入，不登记受管目标。"""

from dataclasses import replace
from uuid import UUID, uuid4

import pytest

from suliu import storage
from suliu.access import approve_result
from suliu.computation.plan import CalculationError, Output, Plan
from suliu.computation.postgres import evaluate
from suliu.governance.records import authorized_transaction
from suliu.sources import Sources, SourceTarget

from . import test_governance as g
from .test_evaluation import ROW, SCHEMA, SUM
from .test_sources import register, submit

base_db = g.db
client = g.client

VALUE = Output(key="value", path=("s",))
FILTER = {"path": ["n"], "op": "ge", "value": "2"}


@pytest.fixture
def db(base_db):
    base_db.settings = base_db.settings.model_copy(update={"max_members": 6})
    return base_db


def batch(client, binding, rows, hidden, positions=None):
    item = submit(client, binding, rows, count=len(rows))
    assert item["validCount"] == len(rows)
    ref = item["submission"]
    g.grant(
        client,
        "submission",
        ref,
        {
            "read": [["a"], ["b"], ["s"], ["n"], [hidden]],
            "project": [["s"]],
            "expression": [["a"], ["b"]],
            "describe": [["n"]],
            "filters": [FILTER],
            "internal": [{"path": [hidden], "value": "on"}],
            "positions": positions,
        },
    )
    return SourceTarget(UUID(ref))


def row(name, n, **changes):
    return ROW | {"s": name, "n": n, "a": "1.00", "other": "off"} | changes


@pytest.fixture
def pair(client, db):
    schema = SCHEMA | {
        "ordered": True,
        "key": [["n"]],
        "fields": SCHEMA["fields"] | {"other": {"value": {"type": "text"}}},
    }
    first = g.setup_source(client, descriptor=schema)
    contract = first["contractRevision"]
    second = register(client, {"revision": contract}, key="second")
    g.grant(
        client,
        "source",
        second["source"],
        {"actions": ["submit"]},
        token="owner",
        purpose="send",
    )
    left = batch(
        client, first, [row("A", 1), row("skip", 2), row("B", 3)], "flag", [0, 2]
    )
    right = batch(
        client,
        second,
        [row("B", 3, other="on", flag="off"), row("C", 4, other="on", a="2.00")],
        "other",
    )
    service = Sources(db, g.ctx())
    with authorized_transaction(db, service.ctx) as tx:

        def resolve(plan):
            return tuple(
                service.resolve_in(
                    tx, target, plan.projections, plan.predicate, plan.expressions
                )[0]
                for target in (left, right)
            )

        yield tx, service, UUID(contract), resolve


def run(tx, fixed, plan, *, max_bytes=8192):
    return evaluate(
        tx, plan, fixed, role="input", ordinal=2, max_members=6, max_bytes=max_bytes
    )


def test_single_relation_and_occurrences(pair, db):
    tx, service, contract, resolve = pair
    plan = Plan(outputs=[VALUE])
    left, right = resolve(plan)
    assert (
        left.source != right.source
        and left.scope.decision_ref != right.scope.decision_ref
    )
    assert left.positions == (0, 2)
    assert storage.locate(left, 2) == (left, 2)
    with pytest.raises(storage.ReadError, match="unknown_occurrence"):
        storage.locate(left, 1)
    fixed = storage.compose_slice(
        (left, right), contract_revision=contract, max_members=4, ordered=True
    )
    before = db.statements
    result = run(tx, fixed, plan)
    assert db.statements - before == 2  # 整体选表示一次，求值一次
    assert result.read.members == [{"value": s} for s in "ABBC"]
    assert result.read.positions == (0, 1, 2, 3)
    assert result.read.decision_ref is None
    assert result.bound.source.submission is None
    assert (result.bound.source.role, result.bound.source.ordinal) == ("input", 2)
    assert result.repeatable_prefix and not result.descriptor.key
    assert not fixed.descriptor.key and left.descriptor.key == (("n",),)
    assert [storage.locate(fixed, i) for i in result.read.positions] == [
        (left, 0),
        (left, 2),
        (right, 0),
        (right, 1),
    ]
    limited = run(tx, fixed, Plan(outputs=[VALUE], limit=2))
    assert limited.read.positions == (0, 1) and limited.read.truncated
    assert limited.descriptor.coverage == "partial"
    unique = run(tx, fixed, Plan(outputs=[VALUE], distinct=True))
    assert unique.read.members == [{"value": s} for s in "ABC"]
    assert unique.read.positions == (0, 1, 3)
    assert unique.read.duplicates == {1: (1, 2)}
    with pytest.raises(storage.ReadError, match="not_direct_source"):
        approve_result(tx, service.ctx, unique, recipient="sink")
    with pytest.raises(CalculationError, match="response_limit"):
        run(tx, fixed, plan, max_bytes=40)
    with pytest.raises(storage.ReadError, match="input_limit"):
        storage.compose_slice((left, right), contract_revision=contract, max_members=3)


def test_same_source_batches_keep_local_filters(client, db):
    binding = g.setup_source(client, descriptor=SCHEMA)
    contract = UUID(binding["contractRevision"])
    targets = [
        batch(
            client,
            binding,
            [ROW | {"s": "hidden", "flag": "off"}, ROW | {"s": "kept"}],
            "flag",
        ),
        batch(client, binding, [ROW | {"s": "kept"}, ROW | {"flag": "off"}], "flag"),
    ]
    service = Sources(db, g.ctx())
    with authorized_transaction(db, service.ctx) as tx:
        parts = tuple(service.resolve_in(tx, t, (("s",),), None)[0] for t in targets)
        fixed = storage.compose_slice(parts, contract_revision=contract, max_members=6)
        result = run(tx, fixed, Plan(outputs=[VALUE], distinct=True, limit=1))
        assert result.read.positions == (1,) and not result.read.truncated
        assert result.read.members == [{"value": "kept"}]
        assert result.read.duplicates == {1: (1, 2)}
        assert storage.locate(fixed, 2) == (parts[1], 0)
        assert (
            parts[0].source == parts[1].source
            and parts[0].submission != parts[1].submission
        )
        with pytest.raises(storage.ReadError, match="order_unproven"):
            storage.compose_slice(
                parts, contract_revision=contract, max_members=6, ordered=True
            )


def test_part_conditions_and_shared_predicate(pair):
    tx, _, contract, resolve = pair
    plan = Plan(outputs=[VALUE, SUM], predicate=FILTER)
    left, right = resolve(plan)
    # 同一提交另取一段，只允许表达式。不能借前一段的投影权。
    _, restricted = resolve(Plan(outputs=[SUM], predicate=FILTER))
    with pytest.raises(storage.ReadError, match="field_restricted"):
        run(
            tx,
            storage.compose_slice(
                (left, restricted), contract_revision=contract, max_members=4
            ),
            plan,
        )
    fixed = storage.compose_slice(
        (left, right, left), contract_revision=contract, max_members=6
    )
    with pytest.raises(storage.ReadError, match="field_restricted"):
        storage.open_read(tx, fixed, (("a",),), 3)
    with pytest.raises(storage.ReadError, match="field_restricted"):
        run(tx, fixed, Plan(outputs=[Output(key="raw", path=("a",))], predicate=FILTER))
    result = run(tx, fixed, plan)
    assert not result.repeatable_prefix
    assert result.read.positions == (1, 2, 3, 5)
    assert result.read.members == [
        {"value": s, "total": "2.010" if s == "C" else "1.010"} for s in "BBCB"
    ]
    assert result.bound.dependencies == {
        ("a",),
        ("b",),
        ("n",),
        ("s",),
        ("flag",),
        ("other",),
    }
    common = {("a",), ("b",), ("s",), ("n",)}
    assert list(result.source_dependencies()) == [
        (range(2), left, common | {("flag",)}),
        (range(2, 4), right, common | {("other",)}),
        (range(4, 6), left, common | {("flag",)}),
    ]
    assert storage.locate(fixed, 1) == storage.locate(fixed, 5) == (left, 2)
    assert storage.open_read(tx, fixed, (("s",),), 3).positions == (1, 2, 3)
    with pytest.raises(CalculationError, match="incompatible_predicate"):
        run(tx, fixed, Plan(outputs=[VALUE]))
    with pytest.raises(storage.ReadError, match="incompatible_input"):
        storage.compose_slice((left, right), contract_revision=uuid4(), max_members=4)
    partial = storage.compose_slice(
        (left, replace(right, coverage="partial", missing=1)),
        contract_revision=contract,
        max_members=4,
    )
    assert partial.coverage == "partial" and partial.parts[1].missing == 1
    with pytest.raises(CalculationError, match="incomplete_input"):
        run(tx, partial, plan.model_copy(update={"require_complete": True}))


def test_physical_reorder_and_incomplete_representation(pair, monkeypatch):
    tx, _, contract, resolve = pair
    plan = Plan(outputs=[VALUE])
    left, right = resolve(plan)
    fixed = storage.compose_slice(
        (left, right), contract_revision=contract, max_members=4
    )
    choose = storage.choose_representations

    # 真实移动物理行。测试布局仅替换选表示交出的局部对应。
    def reordered(tx, submissions):
        layouts = choose(tx, submissions)
        if left.submission in layouts:
            layouts[left.submission] = replace(
                layouts[left.submission], remap={0: 12, 2: 10}
            )
        return layouts

    tx.execute(
        """UPDATE storage.member SET position=12-position
                  WHERE representation_id=(SELECT id FROM storage.representation WHERE submission_id=%s)
                  AND position IN (0,2)""",
        (left.submission,),
    )
    monkeypatch.setattr(storage, "choose_representations", reordered)
    direct = storage.open_read(tx, left, (("s",),), 2)
    assert direct.positions == (0, 2) and direct.members == [{"s": "A"}, {"s": "B"}]
    result = run(tx, fixed, plan)
    assert result.read.members == [{"value": s} for s in "ABBC"]
    assert storage.locate(result.read.slice, 1) == (left, 2)
    tx.execute(
        """DELETE FROM storage.member WHERE position=1 AND representation_id=(
                  SELECT id FROM storage.representation WHERE submission_id=%s)""",
        (right.submission,),
    )
    with pytest.raises(storage.ReadError, match="representation_incomplete"):
        run(tx, fixed, Plan(outputs=[VALUE], limit=1))
