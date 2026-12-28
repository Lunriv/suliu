"""交付与实际生产分开清点。过期、关闭、换权不改历史，未读端不能充当来源。"""

from uuid import UUID

import pytest

from suliu.model.registry import resolve_model

from . import test_adoption as adoption
from . import test_analytics as analysis
from . import test_governance as g
from . import test_managed as managed
from .permissions import grant
from .test_analytics_results import result_input
from .test_calculations import request_for
from .test_lineage import authorize, inventory, stop, trace
from .test_materializations import later
from .test_retrieval import TEXT, access, call, load, source

db = analysis.db
client = analysis.client


def retained(client, req, key):
    evaluation = req | {
        "outputs": [{"key": key, "mode": "reference", "expiresAt": later()}]
    }
    return call(client, "evaluations", {"evaluation": evaluation})["outputs"][0][
        "resultRef"
    ]


def production(client, ref, kind, scope=None, *, backward=False, **options):
    return trace(
        client,
        ref,
        kind,
        scope,
        granularity="production",
        direction="backward" if backward else "forward",
        **options,
    )


def saved_chain(client):
    binding = analysis.numeric_source(client, actions=["analyze", "evaluate", "retain"])
    item, _ = analysis.batch(client, binding, 1, [10, 12, 14])
    ref = item["target"]["ref"]
    first = retained(client, request_for(ref, "x"), "x")
    second_request = request_for(first, "display")
    second_request["inputs"][0]["target"]["kind"] = "result"
    last = retained(client, second_request, "display")
    authorize(client)
    return ref, first, last


def test_production_before_delivery_transitive_results_and_scoped_recall(client):
    src, first, last = saved_chain(client)
    assert trace(client, src)["matched"] == 0
    provenance = production(client, last, "result", backward=True)
    assert provenance["matched"] == 2 and not provenance["truncated"]
    stages = {row["result"]: row for row in provenance["items"]}
    (original,) = stages[first]["inputs"]
    assert original["submission"] == src and original["dependencyPaths"] == [["x"]]
    assert original["readPositions"] == [0, 1, 2]
    (link,) = stages[last]["inputs"]
    assert (
        link["result"] == first and link["producer"] == stages[first]["productionRef"]
    )
    assert all(
        row["domain"] == "A" and row["subject"] == "user" for row in stages.values()
    )

    page = production(client, src, "submission", {"path": ["x"]}, limit=1)
    assert page["matched"] == 2 and page["truncated"] and page["nextAfter"]
    tail = production(
        client, src, "submission", {"path": ["x"]}, limit=1, after=page["nextAfter"]
    )
    assert not tail["truncated"] and {
        page["items"][0]["result"],
        tail["items"][0]["result"],
    } == {first, last}
    production(client, first, "result", after=page["nextAfter"], status=409)
    assert production(client, src, "submission", {"path": ["id"]})["matched"] == 0
    assert production(client, first, "result")["matched"] == 1
    trace(client, first, "result", scope={"path": ["unknown"]}, status=422)
    trace(client, first, "result", scope={"position": 3}, status=422)

    reply = analysis.analyze(client, result_input(last), measure="display")
    delivered = reply["deliveryRef"]
    (report,) = trace(client, delivered, "delivery")["items"]
    assert report["processingInputs"][0]["result"] == last
    assert report["processingInputs"][0]["producer"] == stages[last]["productionRef"]
    assert report["processingInputs"][0]["readPositions"] == [0, 1, 2]
    assert src not in str(report) and first not in str(report)
    for target, kind, path in (
        (src, "submission", "x"),
        (first, "result", "display"),
        (last, "result", "display"),
    ):
        page = trace(client, target, kind, {"path": [path], "position": 0})
        assert page["matched"] == page["provided"] == 1
        assert page["items"][0]["deliveryRef"] == delivered
        (output,) = page["items"][0]["processedOutputs"]
        assert output["key"] == "analysis"
    assert trace(client, src, scope={"path": ["id"]})["matched"] == 0
    call(client, f"results/{last}/closures", {"basis": "closed"})
    assert (
        production(client, last, "result", backward=True)["items"]
        == provenance["items"]
    )
    assert trace(client, delivered, "delivery")["items"] == [report]
    order = stop(client, src, {"path": ["x"], "position": 0})
    assert inventory(client, order)["pendingExternal"] == 1


def test_result_readers_cannot_view_production_without_trace_grant(client):
    src, first, last = saved_chain(client)
    for kind, target in (("result", first), ("result", last), ("submission", src)):
        trace(
            client,
            target,
            kind,
            status=404,
            token="user",
            ctx={"domain": "A", "purpose": "use"},
        )
        production(
            client,
            target,
            kind,
            status=404,
            token="user",
            ctx={"domain": "A", "purpose": "use"},
        )
    trace(client, first, "result", status=403, ctx={"domain": "B", "purpose": "govern"})
    # 授予另一域的追溯权并不使域 A 的目标在域 B 可见。
    authorize(client, g.B)
    trace(client, first, "result", status=404, ctx={"domain": "B", "purpose": "govern"})
    production(
        client,
        last,
        "result",
        backward=True,
        status=404,
        ctx={"domain": "B", "purpose": "govern"},
    )


def test_renamed_retained_input_uses_its_own_paths_in_forward_production_and_delivery(
    client,
):
    src, first, last = saved_chain(client)
    next_call = request_for(last, "display")
    next_call["inputs"][0]["target"]["kind"] = "result"
    next_call["outputs"][0]["limit"] = 1
    receipt = call(client, "evaluations", {"evaluation": next_call})
    # 本地字段 display 跟原提交的 x 语义相连，但不能按 x 过滤本地取值。
    page = production(client, src, "submission", {"path": ["x"]})
    parents = {row["result"]: row["inputs"][0] for row in page["items"]}
    assert parents[first]["dependencyPaths"] == [["x"]]
    assert parents[last]["dependencyPaths"] == [["display"]]
    assert (
        parents[first]["memberUse"]["values"]
        == parents[last]["memberUse"]["values"]
        == [0, 1, 2]
    )
    assert not parents[first].get("inherited") and parents[last]["inherited"]
    (direct,) = trace(client, last, "result", {"path": ["display"]})["items"]
    for target, kind, name in ((src, "submission", "x"), (first, "result", "display")):
        (report,) = trace(client, target, kind, {"path": [name]})["items"]
        assert report["deliveryRef"] == receipt["deliveryRef"]
        (link,) = report["processingInputs"]
        assert link["inherited"] and link["result"] == last
        assert link["dependencies"][0]["path"] == ["display"]
        use = link["outputs"][0]["memberUse"]
        assert use == direct["processingInputs"][0]["outputs"][0]["memberUse"]
        assert use["values"] == [0] and use["otherCandidates"] == [1, 2]
    assert not trace(client, src, scope={"path": ["id"]})["matched"]


def test_stop_at_result_position_and_historical_proof(client):
    _, first, last = saved_chain(client)
    supplied = call(client, "deliveries", {"kind": "result", "resultRef": first})
    summary = analysis.analyze(client, result_input(last), measure="display")
    order = stop(client, first, {"path": ["display"], "position": 0}, kind="result")
    assert order["blockedScope"]["position"] == 0 and not order["unresolved"]
    page = inventory(client, order)
    assert page["matched"] == 2 and {r["deliveryRef"] for r in page["items"]} == {
        supplied["deliveryRef"],
        summary["deliveryRef"],
    }
    call(client, "deliveries", {"kind": "result", "resultRef": first}, status=403)
    analysis.analyze(client, result_input(last), measure="display", status=403)
    assert production(client, last, "result", backward=True)["matched"] == 2


@pytest.mark.parametrize("kind", ["calculation", "computation"])
def test_named_actual_output_paths_and_withdrawal(client, kind):
    binding = source(
        client, {"a": TEXT, "b": TEXT}, ["register_computation", "retain", "analyze"]
    )
    item, _ = load(client, binding, [{"a": "red", "b": "blue"}])
    src = item["target"]["ref"]
    req = request_for(src, "a", "b")
    registered = call(
        client,
        "computations",
        {"namespace": "test", "shortKey": "pair", "definition": req.pop("definition")},
        201,
    )
    req["revision"] = rev = registered["revision"]
    target = rev if kind == "calculation" else registered["definition"]
    grant(client, "calculation", rev, {"actions": ["call"]})
    authorize(client)
    direct = call(client, "evaluations", {"evaluation": req})
    result = retained(client, req, "a")
    reused = analysis.analyze(client, result_input(result), "frequency", "display")
    expected = {direct["deliveryRef"], reused["deliveryRef"]}
    page = trace(client, target, kind)
    assert (
        page["matched"] == page["provided"] == 2
        and {r["deliveryRef"] for r in page["items"]} == expected
    )
    assert production(client, target, kind)["items"][0]["result"] == result
    narrow = trace(client, src, scope={"path": ["b"]})
    assert narrow["matched"] == 1
    (record,) = narrow["items"]
    assert [p["key"] for p in record["processedOutputs"]] == ["b"]
    assert record["authorizedMembers"] == record["providedMembers"] == 1
    assert record["processingInputs"][0]["dependencies"] == [
        {"path": ["b"], "reasons": [{"operation": "processing", "output": "b"}]}
    ]
    assert "blue" not in str(page) and "red" not in str(page)
    trace(client, target, kind, scope={"path": ["a"]}, status=422)
    order = stop(client, target, kind=kind)
    assert inventory(client, order)["pendingExternal"] == 2
    call(client, "evaluations", {"evaluation": req}, status=404)
    analysis.analyze(client, result_input(result), "frequency", "display", status=404)


def test_nested_computation_only_matches_used_output_and_its_leaf(client):
    binding = source(client, {"a": TEXT, "b": TEXT}, ["register_computation", "retain"])
    item, _ = load(client, binding, [{"a": "north", "b": "south"}])
    src = item["target"]["ref"]
    leaf = request_for(src, "a")
    authorize(client)

    def register(key, definition):
        record = call(
            client,
            "computations",
            {
                "namespace": "nested",
                "shortKey": key,
                "definition": definition,
            },
            201,
        )
        grant(client, "calculation", record["revision"], {"actions": ["call"]})
        return record["revision"]

    parent = register("base", leaf["definition"])
    direct, computed = {"role": "src"}, {"role": "derived"}

    def project(key, slot, path):
        return {
            "key": key,
            "source": slot,
            "ports": [{"key": "rows", "outputs": [{"key": "value", "expr": [path]}]}],
        }

    outer = register(
        "outer",
        {
            "inputs": [direct, computed],
            "includes": [
                {
                    "slot": computed,
                    "revision": parent,
                    "output": "a",
                    "inputs": [{"slot": direct, "source": direct}],
                }
            ],
            "nodes": [
                project("inside", computed, "display"),
                project("other", direct, "b"),
            ],
            "outputs": [
                {"key": key, "source": {"node": key, "port": "rows"}}
                for key in ("inside", "other")
            ],
        },
    )
    req = {"revision": outer, "inputs": leaf["inputs"], "outputs": [{"key": "other"}]}
    call(client, "evaluations", {"evaluation": req})
    retained(client, req, "other")
    assert production(client, parent, "calculation")["matched"] == 0
    assert trace(client, parent, "calculation")["matched"] == 0
    req["outputs"].append({"key": "inside"})
    given = call(client, "evaluations", {"evaluation": req})
    selected = retained(client, req, "inside")
    (history,) = production(client, parent, "calculation")["items"]
    assert history["result"] == selected and set(history["revisions"]) == {
        parent,
        outer,
    }
    (used,) = trace(client, parent, "calculation")["items"]
    assert used["deliveryRef"] == given["deliveryRef"]
    assert [o["key"] for o in used["processedOutputs"]] == ["inside"]
    assert used["providedMembers"] == 1
    assert [d["path"] for d in used["processingInputs"][0]["dependencies"]] == [["a"]]
    stop(client, parent, kind="calculation")
    call(client, "evaluations", {"evaluation": req}, status=404)
    req["outputs"] = [{"key": "other"}]
    assert call(client, "evaluations", {"evaluation": req})["outputs"][0]["rows"] == [
        {"value": "south"}
    ]


def test_calculated_content_uses_own_positions_and_original_production(client, db):
    binding = source(
        client, {"x": analysis.AMOUNT, "note": TEXT}, ["register_dataset", "evaluate"]
    )
    with db.transaction() as tx:
        model = resolve_model(tx, g.A, revision=UUID(binding["contractRevision"]))
    revision = str(model.revision)
    grant(client, "revision", revision, {"actions": ["bind", "compare"]})
    dataset, rules = adoption.create(client, revision)
    input_, authority = load(
        client, binding, [{"x": "9", "note": "trail"}, {"x": "11", "note": "plain"}]
    )
    src = input_["target"]["ref"]
    request = request_for(src, "x")
    request["definition"]["nodes"][0]["ports"][0]["outputs"] = [
        {"key": k, "expr": [k]} for k in ("x", "note")
    ]
    request["outputs"] = [
        {
            "key": "x",
            "mode": "adopt",
            "adopt": {
                "dataset": dataset,
                "requirement": rules["requirement"],
                "previous": None,
            },
        }
    ]
    fixed = call(client, "evaluations", {"evaluation": request})["outputs"][0]
    content = fixed["content"]
    authorize(client)
    grant(client, "domain", None, {"actions": ["analyze", "search"]}, token="viewer")
    rights = access([["x"], ["note"]]) | {"recipient": "viewer"}
    grant(client, "dataset", dataset, rights, token="viewer")
    grant(client, "content", content, rights, token="viewer")
    (parent,) = production(client, content, "content", backward=True)["items"]
    assert parent["inputs"][0]["submission"] == src
    current = {
        "role": "dataset",
        "ordinal": 0,
        "target": {"kind": "dataset", "ref": dataset},
    }
    known = {
        "role": "dataset",
        "ordinal": 0,
        "target": {"kind": "content", "ref": content, "dataset": dataset},
    }
    for item in (current, known):
        searched = call(
            client,
            "queries",
            {"kind": "search", "inputs": [item], "text": ["note"], "query": "plain"},
            token="viewer",
        )
        assert searched["result"][0]["location"]["record"] == 1
        (report,) = trace(client, searched["deliveryRef"], "delivery")["items"]
        (origin,) = report["searchHits"][0]["origins"]
        assert origin == {
            "content": content,
            "producer": parent["productionRef"],
            "position": 1,
            "paths": [["note"]],
        }
        result = call(
            client,
            "analyses",
            {
                "inputs": [item],
                "method": "describe",
                "measure": ["x"],
                "criterion": analysis.RULE,
            },
            token="viewer",
        )
        assert result["verdict"] == "supported" and result["result"]["mean"] == "10"
        with db.transaction() as tx:
            actual = tx.execute(
                """SELECT submission_id,content_id,positions FROM analytics.evidence_origin
                   WHERE assessment_id=%s""",
                (result["assessmentRef"],),
            ).fetchone()
        assert actual[0] is None and str(actual[1]) == content and actual[2] == [0, 1]
    assert trace(client, src)["provided"] == 4
    assert trace(client, content, "content", {"path": ["x"]})["provided"] == 2
    g.change(client, authority, None)
    call(
        client,
        "queries",
        {"kind": "search", "inputs": [current], "text": ["note"], "query": "plain"},
        status=404,
        token="viewer",
    )
    assert production(client, content, "content", backward=True)["items"] == [parent]


def test_exclusive_computed_adoptions_survive_search_and_analysis(client, db):
    binding = source(client, {"v": TEXT}, ["register_dataset", "register_computation"])
    with db.transaction() as tx:
        model = resolve_model(tx, g.A, revision=UUID(binding["contractRevision"]))
    revision = str(model.revision)
    grant(client, "revision", revision, {"actions": ["bind", "compare"]})
    item, _ = load(client, binding, [{"v": "visible"}])
    keys = ("left", "right")
    definition = request_for(item["target"]["ref"], *keys)
    for port in definition["definition"]["nodes"][0]["ports"]:
        port["outputs"] = [{"key": "v", "expr": ["v"]}]
    rev = call(
        client,
        "computations",
        {
            "namespace": "test",
            "shortKey": "exclusive",
            "definition": definition.pop("definition"),
        },
        201,
    )["revision"]
    grant(
        client,
        "calculation",
        rev,
        {
            "actions": ["call"],
            "exclusive": [
                {"scopeKey": "pair", "alternative": k, "output": k} for k in keys
            ],
        },
    )
    grant(client, "domain", None, {"actions": ["search", "analyze"]}, token="viewer")
    targets = {}
    for k in keys:
        dataset, rules = adoption.create(client, revision, k)
        output = {
            "key": k,
            "mode": "adopt",
            "adopt": {
                "dataset": dataset,
                "requirement": rules["requirement"],
                "previous": None,
            },
        }
        request = definition | {"revision": rev, "outputs": [output]}
        call(client, "evaluations", {"evaluation": request})
        rights = access([["v"]]) | {"recipient": "viewer"}
        grant(client, "dataset", dataset, rights, token="viewer")
        targets[k] = {
            "role": "dataset",
            "ordinal": 0,
            "target": {"kind": "dataset", "ref": dataset},
        }
    search = {"kind": "search", "query": "visible", "text": ["v"]}
    measure = {"method": "frequency", "measure": ["v"]}
    for route, body in (("queries", search), ("analyses", measure)):
        call(client, route, body | {"inputs": [targets["left"]]}, token="viewer")
        call(
            client,
            route,
            body | {"inputs": [targets["right"]]},
            status=403,
            token="viewer",
        )
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT alternative FROM service.disclosure_scope"
        ).fetchall() == [("left",), ("left",)]


def test_retained_managed_data_reports_actual_original_positions(client, db):
    x, _, s, t, adopted, permission, _ = managed.setup(client, db)
    grant(client, "domain", None, {"actions": ["evaluate", "retain"]}, token="viewer")
    request = request_for(x, "v")
    request["inputs"][0]["target"] = managed.request(client, x)["inputs"][0]["target"]
    request["outputs"] = [{"key": "v", "mode": "reference", "expiresAt": later()}]
    response = call(client, "evaluations", {"evaluation": request}, token="viewer")
    ref = response["outputs"][0]["resultRef"]
    assert trace(client, s)["matched"] == trace(client, t)["matched"] == 0
    (parent,) = production(client, ref, "result", backward=True)["items"]
    (material,) = parent["inputs"]
    assert material["dataset"] == x and material["content"] == adopted["content"]
    first, second = material["origins"]
    assert first["submission"] == s and first["positions"] == [0, 1]
    assert second["submission"] == t and second["positions"] == [0, 1]
    assert first["logical"] == [0, 1] and second["logical"] == [2, 3]
    assert first["dependencyPaths"] == [["v"]]
    assert second["dependencyPaths"] == [["gate"], ["v"]]
    assert second["grant"] == permission and "open" not in str(parent)
    gate = {"path": ["gate"], "position": 0}
    assert not production(client, s, "submission", gate)["matched"]
    (affected,) = production(client, t, "submission", gate)["items"]
    (match,) = affected["inputs"][0]["origins"]
    assert match["submission"] == t and match["dependencyPaths"] == [["gate"]]
    # 同一内容内，只有第二段的资格受 gate 控制。字段和位置须命中同一依据。
    content = adopted["content"]
    assert not production(client, content, "content", gate)["matched"]
    affected_gate = {"path": ["gate"], "position": 2}
    (affected,) = production(client, content, "content", affected_gate)["items"]
    (match,) = affected["inputs"][0]["origins"]
    assert match["submission"] == t and match["logical"] == [2, 3]
    assert match["dependencyPaths"] == [["gate"]]
    (one_position,) = production(client, content, "content", {"position": 0})["items"]
    (match,) = one_position["inputs"][0]["origins"]
    assert match["submission"] == s
    delivered = call(
        client, "deliveries", {"kind": "result", "resultRef": ref}, token="viewer"
    )
    direct = call(
        client,
        "evaluations",
        {"evaluation": request | {"outputs": [{"key": "v"}]}},
        token="viewer",
    )
    assert "gate" not in str(direct) and "gate" not in str(delivered)
    assert not trace(client, content, "content", gate)["matched"]
    assert not trace(client, s, scope=gate)["matched"]
    for page in (
        trace(client, content, "content", affected_gate),
        trace(client, t, scope=gate),
    ):
        assert {x["deliveryRef"] for x in page["items"]} == {
            direct["deliveryRef"],
            delivered["deliveryRef"],
        }
        assert "open" not in str(page)
    order = stop(client, t, {"path": ["gate"]})
    assert inventory(client, order)["pendingExternal"] == 2
    call(
        client, "deliveries", {"kind": "result", "resultRef": ref}, 403, token="viewer"
    )
    assert production(client, ref, "result", backward=True)["items"] == [parent]


def test_multisegment_evaluations_and_analyses_only_record_own_positions(client, db):
    binding, model = adoption.setup(client, db)
    s = adoption.submit_values(client, binding, "abc")
    x, base = adoption.create(client, model, partitions=["north", "south"])
    adoption.permit(client, s, x, recipient="viewer", disclose=managed.VALUE)
    grant(
        client,
        "dataset",
        x,
        managed.TARGET
        | {"processor": {"subject": "user", "actor": "user", "role": "member"}},
        token="viewer",
    )
    grant(client, "domain", None, {"actions": ["evaluate", "analyze"]}, token="viewer")
    authorize(client)
    parts = {}
    for name, positions in (("north", [1]), ("south", [2, 0])):
        adopted = adoption.adopt(
            client, x, base | {"scopeKey": name}, adoption.part(s, positions=positions)
        )
        parts[name] = adopted["content"]
    inputs = managed.request(client, x)["inputs"]
    evaluation = request_for(x, "v")
    evaluation["inputs"][0]["target"] = inputs[0]["target"]
    for route, body in (
        ("evaluations", {"evaluation": evaluation}),
        ("analyses", {"inputs": inputs, "method": "frequency", "measure": ["v"]}),
    ):
        delivered = call(client, route, body, token="viewer")
        (report,) = trace(client, delivered["deliveryRef"], "delivery")["items"]
        assert {
            part["content"]: part["readPositions"]
            for part in report["processingInputs"]
        } == {parts["north"]: [0], parts["south"]: [1, 2]}
        if route == "evaluations":
            for part in report["processingInputs"]:
                use = part["outputs"][0]["memberUse"]
                assert use["members"] == use["values"] == part["readPositions"]
                assert use["otherCandidates"] == []
            assert "_readOrdinals" not in str(report)
