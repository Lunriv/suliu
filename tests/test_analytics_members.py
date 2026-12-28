"""同一端上的实际贡献和未入选候选。按原切面实读位置解释，不以最新内容回填。"""

from . import test_analytics as analysis
from . import test_combination as combinations
from . import test_evaluation_engine as transforms
from . import test_governance as governance
from .test_analytics_production import production, retained
from .test_calculations import SLOT, request_for
from .test_history import stamp
from .test_lineage import authorize, trace
from .test_retrieval import access, call, load

db = analysis.db
client = analysis.client


def evaluate(client, request):
    return call(client, "evaluations", {"evaluation": request})


def uses(client, receipt):
    (report,) = trace(client, receipt["deliveryRef"], "delivery")["items"]
    assert "_readOrdinals" not in str(report) and "_proof" not in str(report)
    (entry,) = report["processingInputs"]
    return entry, {link["key"]: link["memberUse"] for link in entry["outputs"]}


def sequence(client, binding, values):
    item, _ = analysis.batch(
        client,
        binding,
        1,
        values,
        permissions=access([["id"], ["x"]])
        | {
            "expression": [["id"], ["x"]],
            "count": True,
        },
    )
    return item["target"]["ref"]


def ranking(ref):
    score = ["score"]
    step = {
        "key": "rank",
        "port": "ordered",
        "source": SLOT,
        "outputs": [{"key": "identifier", "path": ["id"]}],
        "orderBy": [{"path": score, "descending": True}],
        "tieBreak": [{"path": ["id"]}],
        "topK": 2,
        "functions": [
            {"key": "next", "op": "lead", "path": score},
            {
                "key": "pair",
                "op": "sum",
                "path": score,
                "frame": {"mode": "rows", "start": 0, "end": 1},
            },
        ],
    }
    return {
        "definition": {
            "inputs": [SLOT],
            "nodes": [step],
            "outputs": [{"key": "r", "source": {"node": "rank", "port": "ordered"}}],
        },
        "inputs": [
            {
                "source": SLOT,
                "target": {"kind": "source_slice", "ref": ref},
                "aliases": [{"path": score, "actual": ["x"]}],
            }
        ],
        "outputs": [{"key": "r"}],
    }


def test_window_uses_original_positions_for_selected_rows_neighbors_and_candidates(
    client,
):
    binding = analysis.numeric_source(client, actions=["evaluate", "retain"])
    old = sequence(client, binding, [9, 7, 8, 6])
    new = sequence(client, binding, [9, 7, 8, 12])
    authorize(client)
    before = evaluate(client, ranking(old))
    after = evaluate(client, ranking(new))
    prior, previous = uses(client, before)
    current, latest = uses(client, after)
    assert prior["readPositions"] == current["readPositions"] == [0, 1, 2, 3]
    assert previous["r"]["members"] == [0, 2]
    assert previous["r"]["supporting"] == [0, 1, 2]
    assert previous["r"]["otherCandidates"] == [3]
    assert latest["r"]["members"] == [0, 3] and latest["r"]["otherCandidates"] == [1]
    assert latest["r"]["supporting"] == [0, 2, 3]
    (old_hit,) = trace(client, old, scope={"path": ["x"], "position": 3})["items"]
    assert old_hit["deliveryRef"] == before["deliveryRef"]
    link = old_hit["processingInputs"][0]["outputs"][0]["memberUse"]
    assert link["values"] == [0, 1, 2] and link["controls"] == [0, 2]
    assert link["otherCandidates"] == [3]
    (selected,) = trace(client, old, scope={"path": ["id"]})["items"]
    assert selected["processingInputs"][0]["outputs"][0]["memberUse"]["values"] == [
        0,
        2,
    ]
    retained_id = retained(client, ranking(old), "r")
    (recorded,) = production(client, retained_id, "result", backward=True)["items"]
    assert recorded["inputs"][0]["memberUse"] == previous["r"]
    shortened = evaluate(client, ranking(old) | {"outputs": [{"key": "r", "limit": 1}]})
    _, sent = uses(client, shortened)
    assert sent["r"]["members"] == [0]
    assert sent["r"]["supporting"] == [0, 2] and sent["r"]["otherCandidates"] == [1, 3]
    assert uses(client, before)[1] == previous


def test_filtered_and_bounded_output_differs_from_sibling_and_required_branch(client):
    binding = analysis.numeric_source(client, actions=["evaluate"])
    condition = {"path": ["x"], "op": "gt", "value": "5"}
    item, _ = analysis.batch(
        client,
        binding,
        1,
        [1, 7, 8, 9],
        permissions=access([["id"], ["x"]])
        | {
            "positions": [0, 2, 3],
            "filters": [condition],
            "count": True,
        },
    )
    authorize(client)
    request = request_for(item["target"]["ref"], "x", "id")
    first, _ = request["definition"]["nodes"][0]["ports"]
    first["predicate"] = {"op": "gt", "args": [["x"], {"literal": "5"}]}
    request["outputs"][0]["limit"] = 1
    delivered = evaluate(client, request)
    observed, per_output = uses(client, delivered)
    assert observed["readPositions"] == [0, 2, 3]
    assert (
        per_output["x"]["members"]
        == per_output["x"]["values"]
        == per_output["x"]["controls"]
        == [2]
    )
    assert per_output["x"]["otherCandidates"] == [0, 3]
    assert per_output["x"]["excludedControls"] == [0]
    assert per_output["id"]["members"] == [0, 2, 3]
    assert per_output["id"]["controls"] == per_output["id"]["otherCandidates"] == []
    request["definition"]["nodes"].extend(
        [
            {
                "key": "size",
                "port": "n",
                "source": SLOT,
                "scalar": True,
                "measures": [{"key": "n", "op": "count"}],
            },
            {
                "key": "check",
                "ports": [
                    {
                        "key": "valid",
                        "expr": {
                            "op": "gt",
                            "args": [{"node": "size", "port": "n"}, {"literal": 1}],
                        },
                    }
                ],
            },
        ]
    )
    request["definition"]["outputs"][0]["requires"] = [
        {"node": "check", "port": "valid"}
    ]
    request["outputs"] = request["outputs"][:1]
    only = evaluate(client, request)
    _, required = uses(client, only)
    assert set(required) == {"x"}
    assert required["x"]["prerequisites"] == [0, 2, 3]
    assert required["x"]["members"] == [2]
    assert required["x"]["otherCandidates"] == []
    response = trace(client, only["deliveryRef"], "delivery", granularity="query")
    assert "memberUse" not in str(response) and "readPositions" not in str(response)


def test_aggregate_member_population_is_not_its_value_contribution(client):
    binding = analysis.numeric_source(client, actions=["evaluate"])
    src = sequence(client, binding, [1, 7, 8, 9])
    authorize(client)
    request = {
        "definition": {
            "inputs": [SLOT],
            "nodes": [
                {
                    "key": "group",
                    "port": "all",
                    "source": SLOT,
                    "measures": [
                        {
                            "key": "total",
                            "op": "sum",
                            "path": ["x"],
                            "where": {"path": ["x"], "op": "gt", "value": "5"},
                        }
                    ],
                }
            ],
            "outputs": [{"key": "total", "source": {"node": "group", "port": "all"}}],
        },
        "inputs": [{"source": SLOT, "target": {"kind": "source_slice", "ref": src}}],
        "outputs": [{"key": "total"}],
    }
    delivered = evaluate(client, request)
    _, outputs = uses(client, delivered)
    actual = outputs["total"]
    assert actual["members"] == actual["controls"] == [0, 1, 2, 3]
    assert actual["values"] == [1, 2, 3]
    assert actual["otherCandidates"] == []


def test_join_rechecks_an_unmatched_key_and_keeps_the_old_positions(client):
    binding = analysis.numeric_source(client, actions=["evaluate"])

    def material(ids):
        item, _ = load(client, binding, [{"id": i, "x": str(i * 7)} for i in ids])
        return item["target"]

    left = material([1, 2])
    original = material([2, 3])
    changed = material([2, 1])
    roles = [{"role": side} for side in ("left", "right")]
    revision = binding["contractRevision"]

    def interaction(right):
        return {
            "operation": "join",
            "how": "inner",
            "targetGrain": "record",
            "inputs": [
                slot
                | {
                    "domain": "A",
                    "ordinal": 0,
                    "revision": revision,
                    "target": target,
                    "keys": [["id"]],
                    "projection": [["x"]],
                }
                for slot, target in zip(roles, (left, right), strict=True)
            ],
        }

    terms = interaction(original), interaction(changed)
    governance.grant(
        client, "revision", revision, combinations.terms(*terms, recipient="user")
    )
    authorize(client)
    graph = {
        "inputs": roles,
        "nodes": [
            {
                "key": "join",
                "port": "paired",
                "how": "inner",
                "left": roles[0],
                "right": roles[1],
                "on": [{"left": ["id"], "right": ["id"]}],
                "outputs": [
                    {"key": s, "side": s, "path": ["x"]} for s in ("left", "right")
                ],
            }
        ],
        "outputs": [{"key": "pairs", "source": {"node": "join", "port": "paired"}}],
    }

    def inspect(term):
        req = {
            "definition": graph,
            "inputs": [
                {"source": slot, "target": end["target"]}
                for slot, end in zip(roles, term["inputs"], strict=True)
            ],
            "combinations": [{"combination": term, "validAt": stamp(50)}],
            "outputs": [{"key": "pairs"}],
        }
        sent = evaluate(client, req)
        (delivered,) = trace(client, sent["deliveryRef"], "delivery")["items"]
        return delivered, {
            i["role"]: i["outputs"][0]["memberUse"]
            for i in delivered["processingInputs"]
        }

    first, before = inspect(terms[0])
    second, after = inspect(terms[1])
    assert first["providedMembers"] == 1 and second["providedMembers"] == 2
    assert before["left"]["members"] == before["left"]["controls"] == [1]
    assert before["right"]["members"] == before["right"]["controls"] == [0]
    assert before["left"]["otherCandidates"] == [0] and before["right"][
        "otherCandidates"
    ] == [1]
    for link in after.values():
        assert (
            link["members"] == link["controls"] == [0, 1]
            and not link["otherCandidates"]
        )
    (affected,) = trace(client, original["ref"], scope={"path": ["id"], "position": 1})[
        "items"
    ]
    assert affected["deliveryRef"] == first["deliveryRef"]
    assert affected["processingInputs"][0]["outputs"][0]["memberUse"][
        "otherCandidates"
    ] == [1]


def test_actual_scalar_can_reject_all_rows_without_fabricating_short_circuit_use(
    client,
):
    binding = analysis.numeric_source(client, actions=["evaluate"])
    source = sequence(client, binding, [9, 10])
    small = sequence(client, binding, [2])
    large = sequence(client, binding, [2, 3])
    authorize(client)

    def condition(reference, skipped=False):
        req = request_for(source, "x")
        gate = {"role": "gate"}
        req["definition"]["inputs"].append(gate)
        req["definition"]["nodes"].append(
            {
                "key": "count",
                "source": gate,
                "port": "size",
                "scalar": True,
                "measures": [{"op": "count", "key": "n"}],
            }
        )
        req["inputs"].append(
            {"source": gate, "target": {"kind": "source_slice", "ref": reference}}
        )
        expr = {"op": "gt", "args": [{"node": "count", "port": "size"}, {"literal": 1}]}
        if skipped:
            expr = {"op": "and", "args": [{"literal": False}, expr]}
        req["definition"]["nodes"][0]["ports"][0]["predicate"] = expr
        delivered = evaluate(client, req)
        (report,) = trace(client, delivered["deliveryRef"], "delivery")["items"]
        return report["providedMembers"], {
            e["role"]: e["outputs"][0]["memberUse"] for e in report["processingInputs"]
        }

    empty, rejected = condition(small)
    assert empty == 0 and rejected["gate"]["excludedControls"] == [0]
    assert rejected["gate"]["controls"] == [] and rejected["src"][
        "otherCandidates"
    ] == [0, 1]
    count, accepted = condition(large)
    assert count == 2 and accepted["gate"]["controls"] == [0, 1]
    assert accepted["gate"]["excludedControls"] == [] and accepted["src"][
        "members"
    ] == [0, 1]
    empty, skipped = condition(large, True)
    assert empty == 0 and skipped["gate"]["excludedControls"] == []
    assert skipped["gate"]["controls"] == [] and skipped["gate"]["otherCandidates"] == [
        0,
        1,
    ]


def test_unnested_rejections_link_to_each_excluded_child_without_recording_literals():
    desc = transforms.model(
        items={"value": {"type": "array", "items": transforms.TEXT["value"]}}
    )
    method = transforms.one(
        {"value": ["element"]},
        unnest={"path": ["items"], "key": "element"},
        predicate={"op": "eq", "args": [["element"], {"literal": "included"}]},
    )
    result = transforms.run(
        method, desc, [{"items": ["skip-first", "included", "skip-last"]}]
    )
    assert result.members == [{"value": "included"}]
    assert result.evidence["excluded"] == [[0, 0, "failed"], [0, 2, "failed"]]
    assert result.evidence["excludedControls"] == {
        "0": [("element",)],
        "1": [("element",)],
    }
    assert "skip-first" not in str(result.evidence) and "included" not in str(
        result.evidence
    )


def test_array_fields_trace_element_values_and_filtered_offsets_to_actual_argument(
    client,
):
    binding = analysis.numeric_source(
        client,
        actions=["evaluate"],
        fields={
            "items": {"value": {"type": "array", "items": transforms.TEXT["value"]}}
        },
    )
    fields = [["id"], ["items"]]
    src, _ = load(
        client,
        binding,
        [
            {"id": "1", "items": ["skipped", "kept"]},
            {"id": "2", "items": ["only"]},
            {"id": "3", "items": []},
        ],
        permissions=access(fields) | {"expression": fields},
    )
    ref = src["target"]["ref"]
    authorize(client)
    req = request_for(ref, "items")
    req["inputs"][0]["aliases"] = [{"path": ["entries"], "actual": ["items"]}]
    req["definition"]["nodes"][0]["ports"][0].update(
        unnest={"path": ["entries"], "key": "element", "position": "offset"},
        predicate={
            "op": "and",
            "args": [
                {"op": "gt", "args": [["offset"], {"literal": 0}]},
                {"literal": True},
            ],
        },
        outputs=[{"key": "value", "expr": ["element"]}, {"key": "id", "expr": ["id"]}],
    )
    result = evaluate(client, req)
    assert result["outputs"][0]["rows"] == [{"id": "1", "value": "kept"}]
    (record,) = trace(client, ref, scope={"path": ["items"]})["items"]
    use = record["processingInputs"][0]["outputs"][0]["memberUse"]
    assert use["members"] == use["values"] == use["controls"] == [0]
    assert use["excludedControls"] == [0, 1] and use["otherCandidates"] == [1, 2]
    assert all(word not in str(record) for word in ("skipped", "kept", "only"))
    (record,) = trace(client, ref, scope={"path": ["id"]})["items"]
    use = record["processingInputs"][0]["outputs"][0]["memberUse"]
    assert use["values"] == [0] and use["controls"] == use["excludedControls"] == []


def test_delivery_cap_does_not_redefine_ranking_or_population(client, db):
    from .test_service import service_app

    binding = analysis.numeric_source(client, actions=["evaluate"])
    source = sequence(client, binding, [6, 7, 9, 8])
    both = ranking(source)
    both["definition"]["nodes"].append(
        {
            "key": "population",
            "port": "total",
            "source": SLOT,
            "measures": [{"key": "n", "op": "count"}],
        }
    )
    both["definition"]["outputs"].append(
        {"key": "n", "source": {"node": "population", "port": "total"}}
    )
    both["outputs"].append({"key": "n"})
    ranked, total = evaluate(client, both)["outputs"]
    assert [row["identifier"] for row in ranked["rows"]] == ["3", "4"]
    assert total["rows"] == [{"n": "4"}]
    prefix = both | {"outputs": [{"key": "r", "limit": 1}, {"key": "n"}]}
    shortened, tally = evaluate(client, prefix)["outputs"]
    assert shortened["truncated"] and shortened["rows"] == ranked["rows"][:1]
    assert tally["rows"] == total["rows"] and tally["evidence"]["population"] == 4

    def issued():
        with db.transaction() as tx:
            return tx.execute("SELECT count(*) FROM service.handoff").fetchone()[0]

    narrow = both | {"outputs": [{"key": "n"}]}
    only_count = client.post(
        "/api/v1/evaluations",
        headers={"Authorization": "Bearer user"},
        json={"domain": "A", "purpose": "use", "evaluation": narrow},
    )
    assert only_count.json()["outputs"][0]["rows"] == total["rows"]
    budget = db.settings.model_copy(
        update={"max_response_bytes": len(only_count.content) + 64}
    )
    with governance.TestClient(service_app(budget)) as limited:
        assert evaluate(limited, narrow)["outputs"][0]["rows"] == total["rows"]
        prior = issued()
        for request in (both, prefix):
            assert (
                call(limited, "evaluations", {"evaluation": request}, 422)["reason"]
                == "response_limit"
            )
        assert issued() == prior
