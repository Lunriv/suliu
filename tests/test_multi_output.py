"""同一次读取可以共享工作。每端的取值、控制和交付范围须独立解释。"""

from suliu import storage
from suliu.computation import transform

from . import test_adoption as a
from . import test_combination as combo
from . import test_governance as g
from . import test_lineage as lineage
from . import test_sources as sources
from .test_calculations import post, request_for
from .test_evaluation_engine import N
from .test_materializations import later
from .test_service import get

base_db = g.db
db = a.db
client = g.client


def pair(client, left=("a", "b"), right=("c",)):
    source = g.setup_source(client, descriptor=a.MODEL)
    g.grant(client, "domain", None, {"actions": ["evaluate", "retain"]})
    fields = [["v"]]
    ids = [a.submit_values(client, source, rows) for rows in (left, right)]
    for ref in ids:
        g.grant(
            client,
            "submission",
            ref,
            {
                "actions": ["verify_delivery"],
                "count": True,
                "read": fields,
                "project": fields,
                "expression": fields,
                "describe": fields,
                "disclose": fields,
                "recipient": "user",
            },
        )
    a_slot, b_slot = {"role": "A"}, {"role": "B"}
    count = {"node": "population", "port": "count"}
    shared = {"node": "prepare", "port": "common"}
    gate = {"node": "quality", "port": "ready"}
    definition = {
        "inputs": [a_slot, b_slot],
        "nodes": [
            {
                "key": "prepare",
                "source": a_slot,
                "ports": [
                    {"key": "common", "outputs": [{"key": "value", "expr": ["v"]}]}
                ],
            },
            {
                "key": "population",
                "source": b_slot,
                "port": "count",
                "measures": [{"key": "n", "op": "count"}],
                "scalar": True,
            },
            {
                "key": "quality",
                "ports": [
                    {
                        "key": "ready",
                        "expr": {"op": "gt", "args": [count, {"literal": 0}]},
                    }
                ],
            },
            {
                "key": "selected",
                "source": shared,
                "ports": [
                    {
                        "key": "checked",
                        "predicate": gate,
                        "outputs": [{"key": "value", "expr": ["value"]}],
                    }
                ],
            },
        ],
        "outputs": [
            {"key": "X", "source": shared},
            {"key": "Y", "source": {"node": "selected", "port": "checked"}},
        ],
    }
    return {
        "definition": definition,
        "inputs": [
            {"source": slot, "target": {"kind": "source_slice", "ref": ref}}
            for slot, ref in zip(definition["inputs"], ids, strict=True)
        ],
        "outputs": [{"key": "X"}, {"key": "Y"}],
    }


def retain_pair(client, both):
    outputs = [
        {"key": key, "mode": "reference", "expiresAt": later()} for key in ("X", "Y")
    ]
    return post(client, "evaluations", {"evaluation": both | {"outputs": outputs}})[
        "outputs"
    ]


def test_outlet_scope_and_shared_work_survive_selective_withdrawal(
    client, db, monkeypatch
):
    both = pair(client)
    a_ref, b_ref = [i["target"]["ref"] for i in both["inputs"]]
    x = both | {"outputs": [{"key": "X"}]}
    expected = [{"value": "a"}, {"value": "b"}]
    reads, steps = [], []
    original = storage.open_read
    apply = transform.apply

    def watch(tx, fixed, *args, **kwargs):
        reads.append(str(fixed.submission))
        return original(tx, fixed, *args, **kwargs)

    def measure(op, *args, **kwargs):
        steps.append(op.port.key)
        return apply(op, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "open_read", watch)
        patch.setattr(transform, "apply", measure)
        assert (
            post(client, "evaluations", {"evaluation": x})["outputs"][0]["rows"]
            == expected
        )
        assert reads == [a_ref] and steps == ["common"]
        reads.clear()
        steps.clear()
        data = post(client, "evaluations", {"evaluation": both})
        assert [v["rows"] for v in data["outputs"]] == [expected, expected]
        assert sorted(reads) == sorted([a_ref, b_ref]) and steps.count("common") == 1
    receipt = data["deliveryRef"]
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT output_key,role_key,dependencies FROM service.output_input
            WHERE delivery_id=%s ORDER BY output_key,role_key""",
            (receipt,),
        ).fetchall() == [("X", "A", [["v"]]), ("Y", "A", [["v"]]), ("Y", "B", [])]
    historic = get(client, "deliveries/" + receipt)
    saved = retain_pair(client, both)
    lineage.authorize(client)
    lineage.stop(client, b_ref)
    assert (
        post(client, "evaluations", {"evaluation": x})["outputs"][0]["rows"] == expected
    )
    post(client, "evaluations", {"evaluation": both}, 403)
    claims = [{"kind": "result", "resultRef": item["resultRef"]} for item in saved]
    assert post(client, "deliveries", claims[0])["outputs"][0]["rows"] == expected
    post(client, "deliveries", claims[1], 403)
    assert get(client, "deliveries/" + receipt) == historic


def test_selective_withdrawal_blocks_query_rebinding_reuse_and_claim(client, db):
    both = pair(client)
    x, y = retain_pair(client, both)
    assert x["resultRef"] != y["resultRef"]
    expected = [{"value": "a"}, {"value": "b"}]

    def exercise(port, status=200):
        ref = port["resultRef"]
        claim = {"kind": "result", "resultRef": ref}
        rebound = request_for(ref, "value")
        rebound["inputs"][0]["target"]["kind"] = "result"
        reuse = both | {"outputs": [{"key": port["key"], "reuse": ref}]}
        direct = post(client, "queries", claim, status)
        nested = post(client, "evaluations", {"evaluation": rebound}, status)
        reused = post(client, "evaluations", {"evaluation": reuse}, status)
        taken = post(client, "deliveries", claim, status)
        if status == 200:
            for reply in (direct, reused, taken):
                assert reply["outputs"][0]["rows"] == expected
            assert reused["outputs"][0]["reused"]
            assert nested["outputs"][0]["rows"] == [{"display": "a"}, {"display": "b"}]
            return taken["deliveryRef"]

    lineage.authorize(client)
    exercise(x)
    issued = exercise(y)
    before = get(client, "deliveries/" + issued)
    # 两端的值完全相同，只有 Y 使用 B 提供的筛选条件。
    lineage.stop(client, both["inputs"][1]["target"]["ref"])
    exercise(x)
    exercise(y, 403)
    assert get(client, "deliveries/" + issued) == before
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (12,)
        assert tx.execute("SELECT count(*) FROM computation.production").fetchone() == (
            2,
        )


def test_replay_orders_combination_evidence_by_outlet(client):
    """X 先用第一组匹配再取第二组总量。并行取 Y 会改变整图中两组的访问次序。"""
    model, contract = sources.signed(client, a.MODEL)
    binding = sources.register(client, contract)
    sources.allow_submit(client, binding)
    g.grant(client, "domain", None, {"actions": ["evaluate", "retain"]})
    fields = [["v"]]
    inputs, rules, nodes, grants = [], [], [], []
    for i, (roles, data, revision) in enumerate(
        [
            ("ab", (("u", "v"), ("v",)), model["revision"]),
            ("cd", (("x", "y"), ("x", "x")), contract["revision"]),
        ]
    ):
        ends = []
        for role, rows in zip(roles, data, strict=True):
            ref = a.submit_values(client, binding, rows)
            g.grant(
                client,
                "submission",
                ref,
                {
                    "read": fields,
                    "describe": fields,
                    "project": fields,
                    "count": True,
                    "disclose": fields,
                    "recipient": "user",
                },
            )
            target = {"kind": "source_slice", "ref": ref}
            inputs.append({"source": {"role": role}, "target": target})
            ends.append(
                {
                    "role": role,
                    "ordinal": 0,
                    "domain": "A",
                    "target": target,
                    "revision": revision,
                    "keys": fields,
                    "projection": fields,
                }
            )
        term = {
            "inputs": ends,
            "operation": "join",
            "how": "inner",
            "targetGrain": "entry",
        }
        rules.append({"combination": term, "validAt": combo.stamp(50)})
        grants.append(
            g.grant(client, "revision", revision, combo.terms(term, recipient="user"))
        )
        nodes.append(
            {
                "key": f"j{i}",
                "port": "pairs",
                "how": "inner",
                "left": {"role": roles[0]},
                "right": {"role": roles[1]},
                "on": [{"left": ["v"], "right": ["v"]}],
                "outputs": [{"key": "v", "side": "left", "path": ["v"]}],
            }
        )
    second = {"node": "j1", "port": "pairs"}
    nodes.extend(
        [
            {
                "key": "total",
                "source": second,
                "port": "n",
                "scalar": True,
                "measures": [{"key": "n", "op": "count", "basis": "pair"}],
            },
            {
                "key": "values",
                "source": {"node": "j0", "port": "pairs"},
                "ports": [
                    {
                        "key": "summary",
                        "outputs": [
                            {"key": "v", "expr": ["v"]},
                            {"key": "n", "expr": {"node": "total", "port": "n"}},
                        ],
                    }
                ],
            },
        ]
    )
    request = {
        "inputs": inputs,
        "combinations": rules,
        "definition": {
            "inputs": [b["source"] for b in inputs],
            "nodes": nodes,
            "outputs": [
                {"key": "X", "source": {"node": "values", "port": "summary"}},
                {"key": "Y", "source": second},
            ],
        },
    }
    first, other = retain_pair(client, request)
    ref = first["resultRef"]
    claim = {"kind": "result", "resultRef": ref}
    assert get(client, "results/" + ref)["state"] == "available"
    expected = [{"v": "v", "n": "2"}]
    assert post(client, "deliveries", claim)["outputs"][0]["rows"] == expected
    result = post(
        client,
        "evaluations",
        {
            "evaluation": request
            | {
                "outputs": [{"key": "X", "reuse": ref}],
            }
        },
    )["outputs"][0]
    assert result["rows"] == expected and result["reused"]
    g.change(client, grants[0]["grant"], None)
    assert post(client, "deliveries", claim, 404)["reason"] == "not_found"
    remaining = post(
        client, "deliveries", {"kind": "result", "resultRef": other["resultRef"]}
    )
    assert remaining["outputs"][0]["rows"] == [{"v": "x"}, {"v": "x"}]


def test_common_prerequisite_and_strict_failure_are_distinct(client, db):
    both = pair(client)
    definition = both["definition"]
    x, y = definition["outputs"]
    x["requires"] = [{"node": "quality", "port": "ready"}]
    reply = post(
        client, "evaluations", {"evaluation": both | {"outputs": [{"key": "X"}]}}
    )
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT role_key,dependencies FROM service.output_input
            WHERE delivery_id=%s ORDER BY role_key""",
            (reply["deliveryRef"],),
        ).fetchall() == [("A", [["v"]]), ("B", [])]
    del x["requires"]
    definition["nodes"][-1]["ports"][0]["outputs"][0]["expr"] = {
        "operand": ["value"],
        "to": N,
    }
    assert (
        post(client, "evaluations", {"evaluation": both}, 422)["reason"]
        == "conversion_failed"
    )
    data = post(client, "evaluations", {"evaluation": both | {"independent": True}})
    assert data["failures"] == [{"key": y["key"], "reason": "conversion_failed"}]
    assert [o["key"] for o in data["outputs"]] == ["X"]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT role_key FROM service.delivery_input WHERE delivery_id=%s",
            (data["deliveryRef"],),
        ).fetchall() == [("A",)]
