"""用实际计算端、虚拟登记、生产和交付复核定向兼容与退役清单。"""

from uuid import UUID

from suliu.model.registry import resolve_model

from . import test_adoption as adoption
from . import test_analytics as analysis
from . import test_evolution as evolution
from . import test_governance as g
from . import test_managed as managed
from . import test_registry as registry
from . import test_retirement as retirement
from .test_analytics_production import retained
from .test_analytics_results import result_input
from .test_analytics_virtual import virtual
from .test_calculations import request_for
from .test_lineage import authorize
from .test_materializations import later
from .test_retrieval import BOOL, TEXT, access, call, load, source

db = analysis.db
client = analysis.client


def setup(client, db, *, actions=()):
    binding = source(
        client,
        {"a": TEXT, "b": TEXT},
        ["register_computation", "evaluate", "retain", "analyze", "search", *actions],
    )
    with db.transaction() as tx:
        original = str(
            resolve_model(tx, g.A, revision=UUID(binding["contractRevision"])).revision
        )
    g.grant(client, "revision", original, {"actions": ["bind", "compare"]})
    item, _ = load(client, binding, [{"a": "north", "b": "south"}])
    target = item["target"]["ref"]
    candidate = evolution.revision(
        client,
        db,
        original,
        {
            "grain": "record",
            "ordered": True,
            "fields": {"a": TEXT, "b": BOOL},
        },
    )
    retirement.permit(client, original)
    evolution.permit(client, candidate)
    authorize(client)
    return original, candidate, binding, target


def registered(client, src, original):
    req = request_for(src, "a", "b")
    req["definition"]["requirements"] = [
        {"source": {"role": "src"}, "revision": original}
    ]
    saved = call(
        client,
        "computations",
        {
            "namespace": "n",
            "shortKey": "pair",
            "definition": req.pop("definition"),
        },
        201,
    )
    req["revision"] = saved["revision"]
    g.grant(
        client,
        "calculation",
        saved["revision"],
        {"actions": ["call", "stop_calculation"]},
    )
    return req, saved


def test_processing_and_productions_are_assessed_per_actual_path(client, db):
    original, candidate, _, src = setup(client, db)
    req, saved = registered(client, src, original)
    direct = call(
        client, "evaluations", {"evaluation": req | {"outputs": [{"key": "a"}]}}
    )
    hit = call(
        client,
        "queries",
        {
            "kind": "search",
            "inputs": [
                {
                    "role": "source",
                    "ordinal": 0,
                    "target": {"kind": "source_slice", "ref": src},
                }
            ],
            "text": ["b"],
            "query": "south",
        },
    )
    a, b = [retained(client, req, key) for key in ("a", "b")]
    measured_a = analysis.analyze(client, result_input(a), "frequency", "display")
    measured_b = analysis.analyze(client, result_input(b), "frequency", "display")
    items = evolution.collect(client, candidate, original, limit=3)
    assert items[direct["deliveryRef"]]["status"] == "excluded"
    assert items[hit["deliveryRef"]]["status"] == "affected"
    assert items[measured_a["deliveryRef"]]["status"] == "excluded"
    assert items[measured_b["deliveryRef"]]["status"] == "affected"
    produced = {r["result"]: r for r in items.values() if r["kind"] == "production"}
    assert produced[a]["outputs"] == ["a"] and produced[a]["status"] == "excluded"
    assert produced[b]["outputs"] == ["b"] and produced[b]["status"] == "affected"
    assert items[saved["revision"]]["kind"] == "calculation"
    assert "north" not in str(items) and "south" not in str(items)
    call(client, f"results/{b}/closures", {"basis": "closed"})
    impact = retirement.decide(client, original)["impact"]
    assert impact["productions"] == 2 and impact["confirmed"] == 4
    assert impact["calculations"] == 1 and impact["virtualSelections"] == 0


def test_hidden_predicate_is_retained_only_by_the_production_that_used_it(client, db):
    mixed, single, _, _, _, _, binding = managed.setup(client, db)
    g.grant(
        client,
        "domain",
        None,
        {"actions": ["evaluate", "retain", "analyze"]},
        token="viewer",
    )
    with db.transaction() as tx:
        original = str(
            resolve_model(tx, g.A, revision=UUID(binding["contractRevision"])).revision
        )
    candidate = evolution.revision(
        client, db, original, adoption.MODEL | {"fields": {"v": TEXT, "gate": BOOL}}
    )
    evolution.permit(client, original, candidate)

    def stage(dataset):
        request = request_for(dataset, "v")
        request["inputs"][0]["target"] = managed.request(client, dataset)["inputs"][0][
            "target"
        ]
        request["outputs"] = [{"key": "v", "mode": "reference", "expiresAt": later()}]
        output = call(client, "evaluations", {"evaluation": request}, token="viewer")[
            "outputs"
        ][0]
        ref = output["resultRef"]
        consumed = call(
            client,
            "analyses",
            {
                "inputs": [result_input(ref)],
                "method": "frequency",
                "measure": ["display"],
            },
            token="viewer",
        )
        assert "gate" not in str(consumed) and "gate" not in str(output)
        return ref, consumed["deliveryRef"]

    affected = stage(mixed)
    unchanged = stage(single)
    uses = evolution.collect(
        client, candidate, original, limit=3, operations=[{"path": ["v"]}]
    )
    by_result = {r["result"]: r for r in uses.values() if r["kind"] == "production"}
    for (ref, delivery), status in ((affected, "affected"), (unchanged, "excluded")):
        for row in (by_result[ref], uses[delivery]):
            assert row["status"] == status
            if status == "affected":
                assert {tuple(d["path"]) for d in row["differences"]} == {("gate",)}
                assert {"action": "equality", "path": ["gate"]} in row["operations"]
    assert "open" not in str(uses)


def test_never_executed_fixed_revision_is_not_an_observation(client, db):
    original, candidate, _, src = setup(client, db)
    _, saved = registered(client, src, original)
    items = evolution.collect(client, candidate, original)
    declared = items[saved["revision"]]
    assert declared["kind"] == "calculation" and declared["current"]
    assert declared["outputs"] == ["a", "b"]
    assert declared["status"] == "affected"
    assert {r["kind"] for r in items.values()}.isdisjoint({"production", "delivery"})
    stopped = retirement.decide(client, original)["impact"]
    assert (
        stopped["calculations"] == 1
        and stopped["confirmed"] == stopped["productions"] == 0
    )
    call(
        client,
        f"computations/{saved['definition']}/stops",
        {
            "expectedRevision": saved["revision"],
            "basis": "superseded",
        },
    )
    after = evolution.collect(client, candidate, original)
    assert after[saved["revision"]]["current"] is False
    assert retirement.decide(client, original, "retire")["impact"]["calculations"] == 0


def test_nested_declaration_only_uses_the_selected_parent_port(client, db):
    original, candidate, _, src = setup(client, db)
    _, saved = registered(client, src, original)
    direct, computed = {"role": "src"}, {"role": "derived"}
    outer = {
        "inputs": [direct, computed],
        "includes": [
            {
                "revision": saved["revision"],
                "output": "a",
                "slot": computed,
                "inputs": [{"slot": direct, "source": direct}],
            }
        ],
        "nodes": [
            {
                "key": key,
                "source": slot,
                "ports": [
                    {"key": "rows", "outputs": [{"key": "value", "expr": [field]}]}
                ],
            }
            for key, slot, field in (
                ("through", computed, "display"),
                ("other", direct, "b"),
            )
        ],
        "outputs": [
            {"key": name, "source": {"node": name, "port": "rows"}}
            for name in ("through", "other")
        ],
    }
    consumer = call(
        client,
        "computations",
        {"namespace": "n", "shortKey": "outer", "definition": outer},
        201,
    )
    uses = evolution.collect(client, candidate, original)
    selected = uses[consumer["revision"]]
    assert selected["via"] == [saved["revision"]] and selected["outputs"] == ["through"]
    assert (
        selected["status"] == "excluded"
        and uses[saved["revision"]]["status"] == "affected"
    )
    retirement.decide(client, original)
    blocked = retirement.decide(client, original, action="retire")
    assert blocked["outcome"] == "blocked"
    # 只需处理直接固定的上游版，嵌入它的端不重复记作同一项模型绑定。
    assert blocked["impact"]["calculations"] == 1
    assert [
        (r["action"], r["ref"])
        for r in blocked["impact"]["items"]
        if r["action"] == "stop_calculation"
    ] == [("stop_calculation", saved["revision"])]
    assert blocked["impact"]["productions"] == 0


def test_virtual_rule_before_first_read_and_after_actual_delivery(client, db):
    current, content, rev, src, _ = virtual(client, db)
    with db.transaction() as tx:
        model, selection = tx.execute(
            """SELECT r.model_revision,a.id FROM storage.revision r
            JOIN storage.adoption a ON a.revision_id=r.id WHERE r.id=%s""",
            (content,),
        ).fetchone()
    original = str(model)
    candidate = evolution.revision(
        client,
        db,
        original,
        {
            "grain": "record",
            "ordered": True,
            "fields": {"x": analysis.AMOUNT, "note": BOOL},
        },
    )
    retirement.permit(client, original)
    evolution.permit(client, candidate)
    entries = evolution.collect(client, candidate, original)
    rule = entries[str(selection)]
    assert rule["kind"] == "virtual" and rule["current"]
    assert rev in rule["via"] and src in rule["via"]
    assert not {r["kind"] for r in entries.values()} & {"production", "delivery"}
    actual = analysis.analyze(client, current)
    used = evolution.collect(client, candidate, original)
    assert used[actual["deliveryRef"]]["status"] == "affected"
    impact = retirement.decide(client, original)["impact"]
    assert impact["virtualSelections"] == 1 and impact["confirmed"] == 1


def test_virtual_over_retained_outputs_keeps_upstream_paths_without_new_reads(
    client, db
):
    original, candidate, _, src = setup(client, db, actions=["register_dataset"])
    retained_a, retained_b = [
        retained(client, request_for(src, key), key) for key in ("a", "b")
    ]
    descriptor = {"grain": "record", "ordered": True, "fields": {"display": TEXT}}
    target_model = registry.post(
        client,
        "definitions",
        registry.draft(descriptor) | {"shortKey": "displayed"},
        status=201,
    )
    registry.allow_revision(client, target_model)
    registry.issue(client, target_model)
    g.grant(
        client, "revision", target_model["revision"], {"actions": ["bind", "compare"]}
    )
    query = request_for(retained_a, "display")
    inactive = {"role": "unrequested"}
    query["definition"]["inputs"].append(inactive)
    query["definition"]["nodes"].append(
        {
            "key": "unused",
            "source": inactive,
            "ports": [{"key": "other", "outputs": [{"key": "q", "expr": ["b"]}]}],
        }
    )
    query["definition"]["outputs"].append(
        {"key": "other", "source": {"node": "unused", "port": "other"}}
    )
    saved = call(
        client,
        "computations",
        {
            "namespace": "n",
            "shortKey": "via-material",
            "definition": query.pop("definition"),
        },
        201,
    )
    query["revision"] = saved["revision"]
    g.grant(client, "calculation", saved["revision"], {"actions": ["call"]})

    def choose(key, address):
        dataset = call(
            client,
            "datasets",
            {
                "namespace": "n",
                "stableKey": key,
                "modelRevision": target_model["revision"],
                "scope": ["definition"],
                "requirements": {},
            },
            201,
        )
        ref = dataset["dataset"]
        g.grant(
            client,
            "dataset",
            ref,
            access([["display"]])
            | {
                "actions": ["register_virtual", "verify_delivery"],
            },
        )
        evaluation = query | {
            "inputs": [
                {"source": {"role": "src"}, "target": address},
                {"source": inactive, "target": {"kind": "source_slice", "ref": src}},
            ]
        }
        registered = call(
            client,
            f"targets/{ref}/changes",
            {
                "kind": "dataset",
                "action": "register_virtual",
                "scope": ["batch"],
                "previous": None,
                "requirement": dataset["requirement"],
                "evaluation": evaluation,
            },
        )
        return registered["selection"], ref

    first, _ = choose("first", {"kind": "result", "ref": retained_a})
    second, parent = choose("second", {"kind": "result", "ref": retained_b})
    nested, leaf = choose("nested", {"kind": "dataset", "ref": parent})
    entries = evolution.collect(client, candidate, original, limit=3)
    assert entries[first]["status"] == "excluded"
    assert retained_a in entries[first]["via"] and src not in entries[first]["via"]
    assert entries[second]["status"] == "affected" and not entries[second]["dynamic"]
    assert entries[nested]["status"] == "affected" and entries[nested]["dynamic"]
    assert parent in entries[nested]["via"] and src not in entries[nested]["via"]
    assert not [r for r in entries.values() if r["kind"] == "delivery"]
    impact = retirement.decide(client, original)["impact"]
    assert impact["productions"] == 2 and impact["virtualSelections"] == 0
    assert impact["confirmed"] == impact["calculations"] == 0
    item = {"role": "dataset", "ordinal": 0, "target": {"kind": "dataset", "ref": leaf}}
    measured = analysis.analyze(client, item, "frequency", "display")
    after = evolution.collect(client, candidate, original, limit=3)
    assert after[measured["deliveryRef"]]["status"] == "affected"
