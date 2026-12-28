"""真实 M01 至 M04、M06 链路。HTTP 探针仅比较 U03，不挂载交付接口。"""

from uuid import UUID

import pytest
from fastapi import APIRouter, Request

from suliu.access import approve_result
from suliu.api import UseRequest, create_app
from suliu.computation.plan import CalculationError, Output, Plan
from suliu.database import Database
from suliu.governance.records import Denied, authorized_transaction
from suliu.model.validation import Predicate
from suliu.sources import Sources, SourceTarget
from suliu.storage import ReadError

from . import test_governance as governance
from .test_governance import LIMITED, ctx, grant, identify, load_batch, setup_source
from .test_postgres import running_server
from .test_registry import post
from .test_sources import submit

client = governance.client
db = governance.db

DEC = {
    "type": "decimal",
    "dimension": "D",
    "unit": "U",
    "additive": True,
    "precision": 5,
    "scale": 2,
}
SCHEMA = {
    "grain": "row",
    "ordered": False,
    "fields": {
        "a": {"value": DEC, "required": False, "nullable": True},
        "b": {"value": DEC | {"scale": 3}, "nullable": True},
        "flag": {"value": {"type": "text"}},
        "t": {"value": {"type": "instant", "precision": 6}},
        "s": {"value": {"type": "text"}, "required": False, "nullable": True},
        "n": {
            "value": {"type": "integer", "minimum": 0, "maximum": "9999999999999999"}
        },
    },
}
ROW = {"b": "0.010", "flag": "on", "n": "9007199254740993", "t": "2025-01-01T00:00:00Z"}
ROWS = [ROW | {"a": "999.99", "s": ""}, ROW | {"a": None, "s": None}, ROW | {"b": None}]
SUM = Output(key="total", path=("a",), add=("b",))
FILTERS = [{"path": ["s"], "op": op} for op in ("missing", "null")] + [
    {"path": ["s"], "value": ""},
    {"path": ["a"], "op": "gt", "value": "900.00"},
    {"path": ["a"], "op": "lt", "value": "0.00"},
    {"path": ["t"], "value": "2025-01-01T08:00:00+08:00"},
    {"path": ["n"], "op": "ge", "value": "9007199254740993"},
]


def prepare(client, rows=ROWS, descriptor=SCHEMA):
    binding = setup_source(client, descriptor=descriptor)
    delivery = submit(client, binding, rows, count=len(rows))
    assert delivery["validCount"] == len(rows)
    ref = delivery["submission"]
    grant(
        client,
        "submission",
        ref,
        {
            "read": [[k] for k in descriptor["fields"]],
            "project": [["n"], ["t"], ["s"]],
            "describe": [["n"], ["t"], ["s"], ["a"]],
            "expression": [["a"], ["b"]],
            "disclose": [["a"], ["b"]],
            "recipient": "sink",
            "filters": FILTERS,
            "internal": [{"path": ["flag"], "value": "on"}],
        },
    )
    return SourceTarget(UUID(ref))


def test_arithmetic_and_predicate_scope(client, db):
    target = prepare(client)
    caller = ctx()
    service = Sources(db, caller)
    plan = Plan(outputs=[SUM])
    result = service.evaluate(target, plan)
    assert result.read.members == [{"total": "1000.000"}, {"total": None}, {}]
    assert result.read.fields == (("total",),)
    spec = result.descriptor.fields["total"]
    assert (spec.value.precision, spec.value.scale, spec.required, spec.nullable) == (
        7,
        3,
        False,
        True,
    )
    assert result.bound.dependencies == {("a",), ("b",), ("flag",)}
    assert result.bound.origins == {"total": (("a",), ("b",))}
    with authorized_transaction(db, caller) as tx:
        assert approve_result(tx, caller, result, recipient="sink")
    with pytest.raises(Denied):
        service.evaluate(target, Plan(outputs=[Output(key="total", path=("a",))]))
    for condition, positions in zip(
        FILTERS, [(2,), (1,), (0,), (0,), (), (0, 1, 2), (0, 1, 2)], strict=True
    ):
        filtered = service.evaluate(target, Plan(outputs=[SUM], predicate=condition))
        assert filtered.read.positions == positions
        assert (
            filtered.descriptor.coverage == "complete" and not filtered.read.truncated
        )
        assert (
            service.read(target, (("n",),), predicate=Predicate(**condition)).positions
            == positions
        )
    with pytest.raises(Denied):
        service.evaluate(
            target,
            Plan(
                outputs=[SUM], predicate={"path": ["a"], "op": "ge", "value": "900.00"}
            ),
        )


def test_distinct_limits_and_cap(client, db):
    rows = [
        ROWS[0],
        ROWS[0] | {"t": "2025-01-01T21:00:00+21:00", "n": 9007199254740993},
        ROWS[1],
    ]
    target = prepare(client, rows)
    service = Sources(db, ctx())
    cols = [Output(key=k, path=(k,)) for k in ("n", "t")]
    raw = service.evaluate(target, Plan(outputs=cols, limit=3))
    assert raw.read.positions == (0, 1, 2) and not raw.read.truncated
    reduced = service.evaluate(target, Plan(outputs=cols, distinct=True, limit=1))
    assert reduced.read.positions == (0,) and not reduced.read.truncated
    assert reduced.read.members == [{"n": ROW["n"], "t": ROW["t"]}]
    assert reduced.descriptor.key == (("n",), ("t",))
    limited = service.evaluate(target, Plan(outputs=cols, limit=1))
    assert limited.read.truncated and limited.descriptor.coverage == "partial"
    assert not limited.repeatable_prefix and limited.read.slice.positions == (0, 1, 2)
    assert service.evaluate(target, Plan(outputs=cols, limit=0)).read.truncated
    with pytest.raises(CalculationError, match="output_limit"):
        service.evaluate(target, Plan(outputs=cols, limit=1, requireComplete=True))
    for cap, reason in [
        ({"max_members": 2}, "input_limit"),
        ({"max_response_bytes": 12}, "response_limit"),
    ]:
        small = Database(db.settings.model_copy(update=cap))
        with pytest.raises((ReadError, CalculationError), match=reason):
            Sources(small, ctx()).evaluate(target, Plan(outputs=cols, limit=1))


class Probe(UseRequest):
    plan: Plan


def probe_app(settings):
    router = APIRouter()

    @router.post("/probe/{ref}")
    def probe(request: Request, ref: UUID, body: Probe):
        result = Sources(request.state.db, body.context(request)).evaluate(
            SourceTarget(ref), body.plan
        )
        return {
            "values": result.read.members,
            "descriptor": result.descriptor.model_dump(mode="json"),
            "plan": result.bound.plan.model_dump(mode="json"),
            "submission": result.bound.source.submission,
            "revision": result.bound.source.revision,
            "decision": result.read.decision_ref,
            "truncated": result.read.truncated,
        }

    return create_app(settings, authenticate=identify, routes=[router])


def test_internal_and_http_same_inputs(client, db):
    target = SourceTarget(load_batch(client))
    grant(client, "submission", str(target.ref), LIMITED)

    plan = Plan(
        outputs=[Output(key="x", path=("name",)), Output(key="y", path=("name",))],
        predicate=Predicate(path=("flag",), value="yes"),
    )
    internal = Sources(db, ctx()).evaluate(target, plan)
    with running_server(db.settings, probe_app) as http:
        response = post(
            http,
            f"probe/{target.ref}",
            {
                "purpose": "use",
                "scope": ["batch"],
                "plan": {
                    "outputs": [
                        {"key": "x", "path": ["name"]},
                        {"key": "y", "path": ["name"]},
                    ],
                    "predicate": {"path": ["flag"], "value": "yes"},
                },
            },
            token="user",
        )
    assert response["descriptor"] == internal.descriptor.model_dump(mode="json")
    assert response["plan"] == internal.bound.plan.model_dump(mode="json")
    assert response["submission"] == str(target.ref)
    assert response["revision"] == str(internal.bound.source.revision)
    assert response["truncated"] == internal.read.truncated
    assert internal.read.positions == (1,)
    assert (
        internal.read.members == response["values"] == [{"x": "second", "y": "second"}]
    )
    assert internal.bound.dependencies == {("flag",), ("internal",), ("name",)}
    assert internal.bound.origins == {"x": (("name",),), "y": (("name",),)}
    with db.transaction() as tx:
        for ref in (response["decision"], internal.read.decision_ref):
            deps = tx.execute(
                "SELECT details->'dependencies' FROM governance.audit WHERE id=%s",
                (ref,),
            ).fetchone()[0]
            assert {tuple(p) for p in deps} == internal.bound.dependencies
        assert tx.execute(
            "SELECT count(*) FROM governance.audit WHERE action='disclose'"
        ).fetchone() == (0,)
    with pytest.raises(Denied):
        Sources(db, ctx()).evaluate(
            target, Plan(outputs=[Output(key="safe", path=("object",))])
        )


def test_repeated_members_permutation_and_explicit_distinct(client, db):
    source = setup_source(client, descriptor=SCHEMA)
    service = Sources(db, ctx())
    col = Output(key="copy", path=("s",))
    for rows in ([ROWS[0], ROWS[0]], ROWS, list(reversed(ROWS))):
        accepted = submit(client, source, rows, count=len(rows))
        ref = accepted["submission"]
        grant(client, "submission", ref, {"read": [["s"]], "project": [["s"]]})
        target = SourceTarget(UUID(ref))
        result = service.evaluate(target, Plan(outputs=[col]))
        unique = service.evaluate(target, Plan(outputs=[col], distinct=True))
        assert len(result.read.members) == len(rows)
        if len(rows) == 2:
            assert result.read.members == [{"copy": ""}, {"copy": ""}]
            assert unique.read.members == [{"copy": ""}]
        else:
            assert len(unique.read.members) == 3
            for item in ({"copy": ""}, {"copy": None}, {}):
                assert (
                    unique.read.members.count(item)
                    == result.read.members.count(item)
                    == 1
                )
        assert not result.descriptor.ordered and not unique.descriptor.key


def test_unsupported_precision_is_not_rounded(client, db):
    wide = SCHEMA | {
        "fields": SCHEMA["fields"] | {"a": {"value": DEC | {"precision": 1000}}}
    }
    target = prepare(client, [ROWS[0]], wide)
    with pytest.raises(CalculationError, match="unsupported_precision"):
        Sources(db, ctx()).evaluate(target, Plan(outputs=[SUM]))


def test_key_retention_and_nested_paths(client, db):
    schema = SCHEMA | {
        "ordered": True,
        "key": [["n"]],
        "fields": SCHEMA["fields"]
        | {
            "record": {
                "value": {
                    "type": "object",
                    "fields": {"v": {"value": {"type": "text"}}},
                },
                "nullable": True,
                "required": False,
            }
        },
    }
    rows = [
        ROW | {"n": 1, "record": {"v": "kept"}},
        ROW | {"n": 2, "record": None},
        ROW | {"n": 3},
    ]
    binding = setup_source(client, descriptor=schema)
    ref = submit(client, binding, rows, count=3)["submission"]
    paths = [["n"], ["record", "v"]]
    grant(client, "submission", ref, {"read": paths, "project": paths})
    caller = Sources(db, ctx())
    target = SourceTarget(UUID(ref))
    alias = Output(key="renamed", path=("n",))
    child = Output(key="value", path=("record", "v"))
    result = caller.evaluate(target, Plan(outputs=[alias, child]))
    assert result.descriptor.key == (("renamed",),) and result.repeatable_prefix
    assert result.read.members == [
        {"renamed": 1, "value": "kept"},
        {"renamed": 2},
        {"renamed": 3},
    ]
    assert not result.descriptor.fields["value"].required
    lost = caller.evaluate(target, Plan(outputs=[child]))
    assert not lost.descriptor.key and lost.bound.properties["key"] == "lost"
    assert lost.read.members == [{"value": "kept"}, {}, {}]
