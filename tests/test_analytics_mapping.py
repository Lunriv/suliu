"""实际跨域交付、组合许可、身份和撤回的范围用同组实参核对。"""

from datetime import UTC, datetime
from uuid import uuid4

from . import test_combination as c
from . import test_governance as g
from . import test_identity as identities
from . import test_interactions as ix
from . import test_lifecycle as lifecycle
from . import test_retirement as retirement
from .test_lineage import inventory, stop, trace
from .test_materializations import later
from .test_retrieval import call

base_db, db, client, inputs = ix.base_db, ix.db, ix.client, ix.inputs


def prepare(api, pair, *, by_identity=False):
    term = c.relation(api, pair, kind="entity" if by_identity else "occurrence")
    term.update(operation="join", how="inner", identity=by_identity)
    c.reader(api, pair, links=True)
    grants = c.permit(api, term)
    return term["mapping"], grants, ix.evaluation(term, ix.join(term))


def linked(api, mapping, *, granularity="supply", **kw):
    return trace(api, mapping, "mapping", granularity=granularity, **kw)


def test_mapping_deliveries_include_transitive_results_and_retirement(client, inputs):
    mapping, grants, request = prepare(client, inputs)
    baseline = [c.direct(client, end) for end, _ in inputs]
    first = ix.run(client, request)["deliveryRef"]
    selection = {"key": "result", "mode": "reference", "expiresAt": later()}
    material = ix.run(client, request | {"outputs": [selection]})["outputs"][0][
        "resultRef"
    ]
    take = {"kind": "result", "resultRef": material, "purpose": "govern"}
    second = call(client, "deliveries", take, token="viewer")["deliveryRef"]
    page = linked(client, mapping)
    assert page["matched"] == page["provided"] == 2
    rows = {r["deliveryRef"]: r for r in page["items"]}
    assert set(rows) == {first, second}
    assert {i["domain"] for i in rows[first]["processingInputs"]} == {"A", "B"}
    assert rows[first]["processedOutputs"][0]["combinations"]
    for domain in ("A", "B"):
        (from_input,) = trace(
            client, first, "delivery", ctx={"domain": domain, "purpose": "govern"}
        )["items"]
        assert {i["domain"] for i in from_input["processingInputs"]} == {"A", "B"}
    (via,) = rows[second]["processingInputs"]
    assert via["result"] == material and via["inherited"]
    assert not linked(client, mapping, grant=str(uuid4()))["items"]
    for grant in grants:
        assert linked(client, mapping, grant=grant)["provided"] == 2
        (rec,) = linked(client, mapping, granularity="production", grant=grant)["items"]
        assert rec["result"] == material and rec["combinations"]
        assert {i["domain"] for i in rec["inputs"]} == {"A", "B"}
    assert not linked(client, mapping, scope={"subject": "other"})["items"]
    assert not linked(client, mapping, scope={"purpose": "other"})["items"]
    retirement.permit(client, mapping)
    impact = retirement.decide(client, mapping, appliesTo="binding")["impact"]
    assert impact["confirmed"] == 2 and impact["productions"] == 1
    assert "_domains" not in impact
    order = stop(client, mapping, kind="mapping")
    inv = inventory(client, order, view="deliveries")
    assert inv["provided"] == inv["pendingExternal"] == 2
    assert {r["deliveryRef"] for r in inv["items"]} == {first, second}
    lifecycle.officer(client)
    g.grant(
        client,
        "domain",
        None,
        {"actions": ["trace"]},
        g.B,
        token="owner",
        purpose="govern",
    )
    unrelated = c.query(
        client,
        c.known(inputs[0][0]["submission"], c.VALUE)
        | {"purpose": "govern", "domain": "A"},
        token="viewer",
    )["deliveryRef"]
    proof = {
        "kind": "external",
        "holder": "viewer",
        "delivery": second,
        "outcome": "erased",
        "evidence": "verified-material",
        "observedAt": datetime.now(UTC).isoformat(),
    }
    lifecycle.verify(client, order, proof | {"delivery": unrelated}, 404)
    assert lifecycle.verify(client, order, proof)["verified"]
    assert inventory(client, order, view="deliveries")["pendingExternal"] == 1
    ix.run(client, request, 404)
    call(client, "deliveries", take, 404, "viewer")
    assert baseline == [c.direct(client, end) for end, _ in inputs]


def test_mapping_grant_identity_cursor_and_both_domain_scopes(client, inputs):
    mapping, grants, request = prepare(client, inputs, by_identity=True)
    pair = {"scopeKey": "shared", "left": inputs[0][0], "right": inputs[1][0]}
    decision = identities.decide(client, pair)["record"]["decision"]
    issued = {ix.run(client, request)["deliveryRef"] for _ in range(2)}
    history = trace(client, decision, "identity_decision")
    assert {r["deliveryRef"] for r in history["items"]} == issued
    uses = history["items"][0]["processedOutputs"][0]["combinationUses"]
    assert uses[0]["identityKind"] == "entity" and uses[0]["identityDecisions"] == [
        decision
    ]
    assert uses[0]["grants"] == grants and uses[0]["mapping"] == mapping
    assert "evidence-confirm" not in str(history) and "sourceFacts" not in str(history)
    stop(client, decision, kind="identity_decision", status=422)
    g.grant(
        client, "domain", None, {"actions": ["trace"]}, token="owner", purpose="govern"
    )
    for view in ("supply", "production"):
        linked(client, mapping, granularity=view, token="owner", status=403)
    trace(client, decision, "identity_decision", token="owner", status=403)
    g.grant(
        client,
        "revision",
        mapping,
        {"actions": ["retire"]},
        token="owner",
        purpose="govern",
    )
    call(
        client,
        f"revisions/{mapping}/retirements",
        {
            "purpose": "govern",
            "scope": ["definition"],
            "reason": "reviewed",
            "action": "stop_adoption",
            "appliesTo": "binding",
        },
        status=403,
        token="owner",
    )
    assert linked(client, mapping, identityDecision=str(uuid4()))["matched"] == 0
    filters = {"grant": grants[0], "identityDecision": decision}
    first = linked(client, mapping, limit=1, **filters)
    assert first["matched"] == 2 and first["truncated"]
    next_page = linked(client, mapping, after=first["nextAfter"], **filters)
    assert {r["deliveryRef"] for r in first["items"] + next_page["items"]} == issued
    linked(client, mapping, grant=grants[1], after=first["nextAfter"], status=409)
    identities.decide(client, pair, "release", decision)
    assert linked(client, mapping, identityDecision=decision)["matched"] == 2
    assert trace(client, decision, "identity_decision")["matched"] == 2
    assert ix.run(client, request, 422)["reason"] == "unresolved_identity"


def test_source_object_identity_never_becomes_an_entity_decision(client, inputs):
    term = c.relation(client, inputs, kind="source_object") | {
        "operation": "join",
        "how": "inner",
        "identity": True,
    }
    for (end, _), domain in zip(inputs, (g.A, g.B), strict=True):
        g.grant(
            client,
            "submission",
            end["submission"],
            {
                "read": [c.VALUE, c.KEY],
                "project": [c.VALUE],
                "describe": [c.VALUE],
                "positions": [1],
                "recipient": "viewer",
                "disclose": [c.VALUE],
            },
            domain,
            **c.WHO,
        )
    grants = c.permit(client, term)
    sent = ix.run(client, ix.evaluation(term, ix.join(term)))
    (entry,) = trace(client, sent["deliveryRef"], "delivery")["items"]
    (use,) = entry["processedOutputs"][0]["combinationUses"]
    assert use["identityKind"] == "source_object" and use["identityDecisions"] == []
    assert all(i["readPositions"] == [1] for i in entry["processingInputs"])
    assert all(
        i["outputs"][0]["memberUse"]["members"] == [1]
        for i in entry["processingInputs"]
    )
    assert use["grants"] == grants
    assert trace(client, grants[0], "combination_grant")["matched"] == 1
    trace(client, grants[0], "identity_decision", status=404)


def test_unmapped_condition_grant_locates_actual_outputs_and_production(client, inputs):
    term = c.relation(client, inputs)
    term.pop("mapping")
    term["operation"] = "condition"
    for i, (end, _) in enumerate(inputs):
        rights = {
            "read": [c.VALUE],
            "count": True,
            "recipient": "viewer",
            "describe": [c.VALUE],
            "project": [c.VALUE],
            "disclose": [c.VALUE],
        }
        g.grant(client, "submission", end["submission"], rights, (g.A, g.B)[i], **c.WHO)
        term["inputs"][i]["keys"] = []
    term["inputs"][0]["projection"] = []
    a, b = ({"role": e["role"]} for e in term["inputs"])
    graph = {
        "inputs": [a, b],
        "nodes": [
            {
                "key": "count",
                "port": "n",
                "source": a,
                "measures": [{"op": "count", "key": "n"}],
                "scalar": True,
            },
            {
                "key": "accept",
                "source": b,
                "ports": [
                    {
                        "key": "valid",
                        "predicate": {
                            "op": "gt",
                            "args": [{"node": "count", "port": "n"}, {"literal": 1}],
                        },
                        "outputs": [{"key": "value", "expr": c.VALUE}],
                    }
                ],
            },
        ],
        "outputs": [{"key": "result", "source": {"node": "accept", "port": "valid"}}],
    }
    req = ix.evaluation(term, graph)
    grants = c.permit(client, term)
    direct = ix.run(client, req)["deliveryRef"]
    (record,) = trace(client, direct, "delivery")["items"]
    for item in record["processingInputs"]:
        use = item["outputs"][0]["memberUse"]
        if item["domain"] == "A":
            assert use["controls"] == item["readPositions"] and use["members"] == []
        else:
            assert use["members"] == item["readPositions"] and use["controls"] == []
    take = {"key": "result", "mode": "reference", "expiresAt": later()}
    saved = ix.run(client, req | {"outputs": [take]})["outputs"][0]["resultRef"]
    indirect = call(
        client,
        "deliveries",
        {"purpose": "govern", "kind": "result", "resultRef": saved},
        token="viewer",
    )["deliveryRef"]
    for domain, grant in zip(("A", "B"), grants, strict=True):
        context = {"domain": domain, "purpose": "govern"}
        page = trace(client, grant, "combination_grant", ctx=context)
        assert page["matched"] == 2 and {r["deliveryRef"] for r in page["items"]} == {
            direct,
            indirect,
        }
        (origin,) = trace(
            client, grant, "combination_grant", ctx=context, granularity="production"
        )["items"]
        assert origin["result"] == saved
        for material in origin["inputs"]:
            mode = "controls" if material["domain"] == "A" else "members"
            assert material["memberUse"][mode] == material["readPositions"]
        (proof,) = origin["combinationUses"]
        assert proof["operation"] == "condition" and proof["mapping"] is None
        assert (
            proof["grants"] == grants and proof["decision"] == origin["combinations"][0]
        )
        assert proof["identityKind"] is None and proof["identityDecisions"] == []
    trace(client, grants[1], "combination_grant", status=404)
    trace(client, grants[0], "combination_grant", {"path": ["code"]}, status=422)
    stop(client, grants[0], kind="combination_grant", status=422)
    g.grant(
        client, "domain", None, {"actions": ["trace"]}, token="owner", purpose="govern"
    )
    trace(client, grants[0], "combination_grant", token="owner", status=403)
    g.change(client, grants[0], None)
    assert trace(client, grants[0], "combination_grant")["provided"] == 2
    ix.run(client, req, 404)
