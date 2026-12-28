"""固定复算与跟踪变化分别核对普通数据集、虚拟输入和已有结果。"""

from copy import deepcopy
from uuid import UUID

import pytest

from . import test_adoption as a
from . import test_governance as g
from . import test_lineage as lineage
from . import test_runtime as work
from . import test_runtime_maintenance as m
from . import test_virtual as virtual
from .test_feedback import put
from .test_materializations import later
from .test_service import get

base_db = a.base_db
db = a.db
client = g.client


def chain(client, db, *, nested=True):
    binding, model, req, target, _, _ = virtual.start(client, db)
    source_ref = req["inputs"][0]["target"]["ref"]
    destination = a.create(client, model, key="final")
    if nested:
        key, props = a.create(client, model, key="virtual")
        change = {"dataset": key, "requirement": props["requirement"], "previous": None}
        virtual.authorize(client, db, change)
    m.authorize(client, db)
    plain = deepcopy(req)
    plain["outputs"] = [{"key": "port", "mode": "adopt", "adopt": target}]

    def select():
        (chosen,) = put(client, "evaluations", {"evaluation": plain})["outputs"]
        target["previous"] = chosen["selection"]
        return chosen

    initial = select()
    use = {"kind": "dataset", "ref": target["dataset"]}
    if nested:
        req["inputs"][0]["target"] = use
        virtual.choose(client, change, req)
        use = {"kind": "dataset", "ref": key}
    body = m.maintain(("copy", None, destination, None))
    body["evaluation"]["inputs"][0]["target"] = use

    def replace(values):
        source, _ = m.source(client, binding, target["dataset"], values)
        plain["inputs"][0]["target"]["ref"] = source
        return select()

    return body, replace, initial, source_ref


def full(client, body):
    spec = body["evaluation"] | {"outputs": [{"key": "copy"}]}
    (out,) = put(client, "evaluations", {"evaluation": spec})["outputs"]
    return out["rows"]


def rows(client, run):
    return m.collect(client, run["outputs"][0]["resultRef"])


def test_nested_includes_accept_other_ports_declared_arguments(client):
    binding = g.setup_source(client, descriptor=a.MODEL)
    g.grant(client, "domain", None, {"actions": [*work.RIGHTS, "register_computation"]})
    left, right, included = ({"role": key} for key in ("left", "right", "included"))
    inputs = []
    grants = {}
    paths = [["v"]]
    for slot, value in ((left, "a"), (right, "b")):
        ref = a.submit_values(client, binding, [value])
        grants[slot["role"]] = g.grant(
            client,
            "submission",
            ref,
            {"read": paths, "project": paths, "disclose": paths, "recipient": "user"},
        )["grant"]
        inputs.append({"source": slot, "target": {"kind": "source_slice", "ref": ref}})

    def node(key, source, *extra):
        fields = [{"key": "v", "expr": ["v"]}, *extra]
        return {
            "key": key,
            "source": source,
            "ports": [{"key": "rows", "outputs": fields}],
        }

    def output(key):
        return {"key": key, "source": {"node": key, "port": "rows"}}

    definition = {
        "inputs": [left],
        "nodes": [node("X", left)],
        "outputs": [output("X")],
    }
    for name in ("leaf", "middle"):
        receipt = put(
            client,
            "computations",
            {"namespace": "nested", "shortKey": name, "definition": definition},
            status=201,
        )
        rev = receipt["revision"]
        g.grant(client, "calculation", rev, {"actions": ["call"]})
        definition = {
            "inputs": [left, included],
            "includes": [
                {
                    "slot": included,
                    "revision": rev,
                    "output": "X",
                    "inputs": [{"slot": left, "source": left}],
                }
            ],
            "nodes": [node("X", included)],
            "outputs": [output("X")],
        }
    definition["inputs"].append(right)
    definition["parameters"] = [{"key": "p", "spec": {"value": {"type": "text"}}}]
    arg = {"key": "arg", "expr": {"parameter": "p"}}
    definition["nodes"].append(node("Y", right, arg))
    definition["outputs"].append(output("Y"))
    request = {
        "definition": definition,
        "inputs": inputs,
        "parameters": {"p": "ok"},
        "outputs": [{"key": "X"}, {"key": "Y"}],
    }
    task = {"action": "evaluate", "expiresAt": work.expiry(), "evaluation": request}
    state = m.launch(client, task)
    assert {o["port"]: m.collect(client, o["resultRef"]) for o in state["outputs"]} == {
        "X": [{"v": "a"}],
        "Y": [{"v": "b", "arg": "ok"}],
    }

    # 即使只选不经过固定上游的 Y，内部角色也不能由调用方绑定。
    extra = inputs[0] | {"source": included}
    for key in ("X", "Y"):
        invalid = request | {"outputs": [{"key": key}], "inputs": [*inputs, extra]}
        reply = put(client, "evaluations", {"evaluation": invalid}, status=422)
        assert reply["reason"] == "unknown_input"

    # 单选 X 不打开 Y 的来源，也不校验 Y 的实参值。未声明的名字仍须拒绝。
    g.change(client, grants["right"], None)
    single = request | {"outputs": [{"key": "X"}], "parameters": {"p": False}}
    (result,) = put(client, "evaluations", {"evaluation": single})["outputs"]
    assert result["rows"] == [{"v": "a"}]
    assert [item["source"]["role"] for item in result["resolvedInputs"]] == ["left"]
    invalid = single | {"parameters": {"unknown": "x"}}
    reply = put(client, "evaluations", {"evaluation": invalid}, status=422)
    assert reply["reason"] == "unknown_parameter"
    extra = inputs[1] | {"source": {"role": "unknown"}}
    invalid = single | {"inputs": [*inputs, extra]}
    reply = put(client, "evaluations", {"evaluation": invalid}, status=422)
    assert reply["reason"] == "unknown_input"


def window(body):
    node = body["evaluation"]["definition"]["nodes"][0]
    node.pop("ports")
    node.update(
        port="value",
        orderBy=[{"path": ["v"]}],
        topK=2,
        outputs=[{"key": "v", "path": ["v"]}],
    )
    return node


def test_late_member_changes_ranked_range_and_preserves_preceding_result(client, db):
    body, replace, _, _ = chain(client, db, nested=False)
    window(body)
    prior = m.launch(client, body)
    first = rows(client, prior)
    assert first == full(client, body) == [{"v": "u"}, {"v": "z"}]
    replace(["u", "z", "a"])
    current = m.continue_with(client, prior, body)
    assert not current["outputs"][0]["reused"]
    assert rows(client, current) == full(client, body) == [{"v": "a"}, {"v": "u"}]
    assert rows(client, prior) == first
    unchanged = m.continue_with(client, current, body)
    assert unchanged["outputs"][0]["reused"]


def test_incomplete_window_cannot_become_global_by_adoption(client, db):
    binding, model = a.setup(client, db)
    target = a.create(client, model, rules={"allowPartial": True})
    ref = a.submit(client, binding, [{"v": "z"}, {"v": "a"}])["submission"]
    paths = [["v"]]
    a.permit(
        client,
        ref,
        target[0],
        project=paths,
        expression=paths,
        describe=paths,
        disclose=paths,
        recipient="user",
        allowPartial=True,
    )
    m.authorize(client, db)
    body = m.maintain(("copy", ref, target, None))
    node = window(body)
    assert put(client, "tasks", body, status=409)["reason"] == "incomplete_input"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.task").fetchone() == (0,)
    node["requireComplete"] = False
    initial = m.launch(client, body)
    output = initial["outputs"][0]
    actual = put(
        client, "deliveries", {"kind": "result", "resultRef": output["resultRef"]}
    )["outputs"][0]
    assert actual["coverage"] == "unknown"
    assert actual["rows"] == full(client, body) == [{"v": "a"}, {"v": "z"}]
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT r.coverage FROM storage.adoption a JOIN storage.revision r ON r.id=a.revision_id
               WHERE a.id=%s""",
            (output["selectionRef"],),
        ).fetchone() == ("unknown",)


def test_filter_change_brings_in_previously_rejected_members(client, db):
    binding, model = a.setup(client, db)
    target = a.create(client, model)
    ref = a.submit_values(client, binding, "abb")
    paths = [["v"]]
    a.permit(
        client,
        ref,
        target[0],
        project=paths,
        describe=paths,
        disclose=paths,
        recipient="user",
        filters=[{"path": ["v"], "value": value} for value in "ab"],
    )
    m.authorize(client, db)
    body = m.maintain(("copy", ref, target, None))
    port = body["evaluation"]["definition"]["nodes"][0]["ports"][0]
    port["predicate"] = {"op": "eq", "args": [["v"], {"literal": "a"}]}
    prior = m.launch(client, body)
    assert rows(client, prior) == full(client, body) == [{"v": "a"}]
    port["predicate"]["args"][1]["literal"] = "b"
    latest = m.continue_with(client, prior, body)
    assert not latest["outputs"][0]["reused"]
    assert rows(client, latest) == full(client, body) == [{"v": "b"}, {"v": "b"}]
    assert rows(client, prior) == [{"v": "a"}]


def test_distinct_input_and_output_partitions_in_one_dataset_are_not_a_cycle(
    client, db
):
    binding, model = a.setup(client, db)
    dataset, base = a.create(client, model, partitions=["source", "destination"])
    virtual.authorize(client, db, {"dataset": dataset})
    m.authorize(client, db)

    def change(values, previous=None):
        incoming, _ = m.source(client, binding, dataset, values)
        candidate = base | {"scopeKey": "source", "expectedSelection": previous}
        return a.adopt(client, dataset, candidate, a.part(incoming))

    origin = change(["one"])
    body = m.maintain(("copy", None, (dataset, base), None))
    spec = body["evaluation"]
    spec["inputs"][0]["target"] = {
        "kind": "dataset",
        "ref": dataset,
        "scopeKey": "source",
    }
    spec["outputs"][0]["adopt"]["scopeKey"] = "destination"
    first = m.launch(client, body)
    assert rows(client, first) == full(client, body) == [{"v": "one"}]
    changed = change(["two", "two"], origin["selection"])
    next_run = m.continue_with(client, first, body)
    assert rows(client, next_run) == full(client, body) == [{"v": "two"}] * 2
    assert not next_run["outputs"][0]["reused"]
    spec["outputs"][0]["adopt"].update(scopeKey="source", previous=changed["selection"])
    cycle = work.submit(client, body | {"workKey": "cycle"})
    failed = get(client, "runs/" + cycle["runRef"])
    assert failed["status"] == "failed" and failed["reason"] == "cyclic_maintenance"
    with db.transaction() as tx:
        heads = m.storage.heads(tx, UUID(dataset))
        assert heads["source"].selection == UUID(changed["selection"])
        assert heads["destination"].selection == UUID(
            next_run["outputs"][0]["selectionRef"]
        )


def test_virtual_maintenance_compares_actual_inner_selections(client, db, monkeypatch):
    body, replace, initial, _ = chain(client, db)
    first = m.launch(client, body)
    original = rows(client, first)
    assert original == full(client, body) == [{"v": "u"}, {"v": "z"}]
    again = m.continue_with(client, first, body)
    assert again["outputs"][0]["reused"]
    replace(["u", "z", "z"])
    with monkeypatch.context() as guard:
        guard.setattr(
            m.storage, "open_read", lambda *a, **k: pytest.fail("opened while polling")
        )
        assert get(client, "tasks/" + again["taskRef"]) == again
        assert get(client, "runs/" + first["runRef"]) == first
    with db.transaction() as tx:
        impact = m.operations_maintenance.affected(
            tx, g.ctx(), UUID(initial["selection"]), 1
        )
        assert impact["items"] == [
            {
                "taskRef": UUID(again["taskRef"]),
                "runRef": UUID(again["runRef"]),
                "port": "copy",
            }
        ]
    actual = full(client, body)
    assert actual == [{"v": "u"}, {"v": "z"}, {"v": "z"}]
    current = m.continue_with(client, again, body)
    assert not current["outputs"][0]["reused"]
    assert rows(client, current) == actual and rows(client, first) == original
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM computation.maintenance"
        ).fetchone() == (2,)
        assert not m.operations_maintenance.affected(
            tx, g.ctx(), UUID(initial["selection"]), 1
        )["items"]


def test_withdrawal_traces_delivered_virtual_result_and_prevents_new_attempts(
    client, db
):
    body, _, _, source = chain(client, db)
    lineage.authorize(client)
    budget = m.budgets.create_budget(
        client, kind="evaluation", amount="2", maxConcurrency=None
    )
    state = m.launch(client, body)
    (out,) = state["outputs"]
    claim = {"kind": "result", "resultRef": out["resultRef"]}
    delivered = put(client, "deliveries", claim)
    scope = {"path": ["v"], "position": 0}
    traced = lineage.trace(client, source, scope=scope)
    assert [item["deliveryRef"] for item in traced["items"]] == [
        delivered["deliveryRef"]
    ], traced
    withdrawal = lineage.stop(client, source, scope)
    assert lineage.inventory(client, withdrawal)["pendingExternal"] == 1
    status = get(client, "runs/" + state["runRef"])
    assert status["status"] == "completed" and not status["outputs"][0]["available"]
    put(client, "deliveries", claim, status=403)
    body["evaluation"]["outputs"][0]["adopt"]["previous"] = out["selectionRef"]
    put(
        client,
        "tasks/" + state["taskRef"] + "/runs",
        {
            "expectedRun": state["runRef"],
            "evaluation": body["evaluation"],
            "expiresAt": body["expiresAt"],
        },
        status=403,
    )
    assert m.budgets.balance(client, budget)["settled"] == "1"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.run").fetchone() == (1,)
        assert tx.execute(
            "SELECT count(*) FROM computation.maintenance"
        ).fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (1,)


@pytest.mark.parametrize("target", ["direct", "virtual"])
def test_queued_and_replayed_evaluations_keep_the_admitted_version(client, db, target):
    body, replace, first, _ = chain(client, db, nested=target == "virtual")
    expected = full(client, body)
    body["action"] = "evaluate"
    body["evaluation"]["outputs"] = [{"key": "copy"}]
    manager = m.Operations(db)
    ticket, _ = manager.register(
        g.ctx(),
        m.WorkRequest.model_validate(m.budgets.CONTEXT | body),
        m.Ticket.model_validate,
    )
    replace(["new"])
    assert full(client, body) == [{"v": "new"}]
    manager.perform(ticket.taskRef, ticket.runRef)
    current = get(client, f"runs/{ticket.runRef}")
    assert current["status"] == "completed", current
    assert rows(client, current) == expected
    repeated = put(
        client,
        f"tasks/{ticket.taskRef}/runs",
        {"expectedRun": str(ticket.runRef), "expiresAt": work.expiry()},
        status=202,
    )
    replay = get(client, "runs/" + repeated["runRef"])
    assert replay["status"] == "completed" and rows(client, replay) == expected
    forged = deepcopy(body) | {"workKey": "external"}
    forged["evaluation"]["inputs"][0]["target"]["selections"] = [first["selection"]]
    if target == "direct":
        put(client, "tasks", forged, status=409)
    put(client, "tasks", forged | {"replay": True}, status=422)


def test_queued_maintenance_detects_inner_selection_movement_without_adopting(
    client, db
):
    body, replace, _, _ = chain(client, db)
    manager = m.Operations(db)
    ticket, _ = manager.register(
        g.ctx(),
        m.WorkRequest.model_validate(m.budgets.CONTEXT | body),
        m.Ticket.model_validate,
    )
    replace(["new"])
    manager.perform(ticket.taskRef, ticket.runRef)
    current = get(client, f"runs/{ticket.runRef}")
    assert (
        current["status"] == "failed" and current["reason"] == "input_boundary_changed"
    ), current
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM computation.maintenance"
        ).fetchone() == (0,)
        target = UUID(body["evaluation"]["outputs"][0]["adopt"]["dataset"])
        assert tx.execute(
            "SELECT count(*) FROM storage.adoption WHERE dataset_id=%s", (target,)
        ).fetchone() == (0,)


@pytest.mark.parametrize("kind", ["at_time", "result"])
def test_maintenance_does_not_turn_an_explicit_cutoff_into_a_live_dependency(
    client, db, kind
):
    body, replace, initial, _ = chain(client, db, nested=False)
    spec = body["evaluation"]
    if kind == "result":
        request = spec | {
            "outputs": [{"key": "copy", "mode": "reference", "expiresAt": later()}]
        }
        (stored,) = put(client, "evaluations", {"evaluation": request})["outputs"]
        saved = stored["resultRef"]
        spec["inputs"][0]["target"] = {"kind": "result", "ref": saved}
    else:
        with db.transaction() as tx:
            cutoff = tx.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        spec["inputs"][0]["target"]["knownAt"] = cutoff
    previous = m.launch(client, body)
    expected = rows(client, previous)
    replace(["later"])
    assert full(client, body) == expected == [{"v": "u"}, {"v": "z"}]
    current = m.continue_with(client, previous, body)
    assert current["outputs"][0]["reused"] and rows(client, current) == expected
    with db.transaction() as tx:
        assert (
            m.operations_maintenance.affected(
                tx, g.ctx(), UUID(initial["selection"]), 1
            )["items"]
            == []
        )
        if kind == "result":
            assert tx.execute(
                "SELECT DISTINCT result_id FROM computation.production_input WHERE result_id IS NOT NULL"
            ).fetchall() == [(UUID(saved),)]
    if kind == "result":
        put(client, "results/" + saved + "/closures", {"basis": "ended"})
        assert not get(client, "runs/" + current["runRef"])["outputs"][0]["available"]
        put(
            client,
            "deliveries",
            {"kind": "result", "resultRef": current["outputs"][0]["resultRef"]},
            status=409,
        )
        put(
            client,
            "tasks/" + current["taskRef"] + "/runs",
            {
                "expectedRun": current["runRef"],
                "evaluation": spec,
                "expiresAt": body["expiresAt"],
            },
            status=409,
        )
        with db.transaction() as tx:
            assert tx.execute(
                "SELECT count(*) FROM computation.maintenance"
            ).fetchone() == (1,)
