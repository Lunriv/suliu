"""由真实计算请求固定输入，按受影响端采用。输入和输出前版分别核实。"""

from uuid import UUID, uuid4

import pytest

from suliu import evaluations, operations_maintenance, storage
from suliu.operations import Operations
from suliu.operations_task_api import Ticket, WorkRequest
from suliu.runtime import RuntimeConflict

from . import test_adoption as a
from . import test_governance as g
from . import test_lineage as lineage
from . import test_runtime as work
from . import test_runtime_budget as budgets
from .test_feedback import put
from .test_service import get

base_db = a.base_db
db = a.db
client = g.client


def authorize(client, db):
    with db.transaction() as tx:
        prior = tx.execute(
            """SELECT id FROM governance.grant_record
               WHERE subject='user' AND closed_at IS NULL AND permissions->'actions' ? 'register_dataset'"""
        ).fetchone()[0]
    g.change(client, str(prior), None)
    g.grant(client, "domain", None, {"actions": work.RIGHTS})


def source(client, binding, target, values):
    ref = a.submit_values(client, binding, values)
    grant = a.permit(
        client,
        ref,
        target,
        project=[["v"]],
        expression=[["v"]],
        describe=[["v"]],
        disclose=[["v"]],
        recipient="user",
        actions=["process", "assess", "verify_delivery"],
    )
    return ref, grant


def maintain(*ports):
    spec = {"inputs": [], "nodes": [], "outputs": []}
    body = {"definition": spec, "inputs": [], "outputs": []}
    for key, ref, (target, contract), previous in ports:
        slot = {"role": key}
        spec["inputs"].append(slot)
        spec["nodes"].append(
            {
                "key": key,
                "source": slot,
                "ports": [{"key": "value", "outputs": [{"key": "v", "expr": ["v"]}]}],
            }
        )
        spec["outputs"].append({"key": key, "source": {"node": key, "port": "value"}})
        body["inputs"].append(
            {"source": slot, "target": {"kind": "source_slice", "ref": ref}}
        )
        body["outputs"].append(
            {
                "key": key,
                "mode": "adopt",
                "adopt": {
                    "dataset": target,
                    "previous": previous,
                    "requirement": contract["requirement"],
                },
            }
        )
    return {
        "workKey": "maintain",
        "action": "maintain",
        "expiresAt": work.expiry(),
        "evaluation": body,
    }


def test_pins_model_and_no_body_until_execution_guards_stale_predecessor(
    client, db, monkeypatch
):
    binding, model = a.setup(client, db)
    target = a.create(client, model)
    first, _ = source(client, binding, target[0], "ab")
    second, _ = source(client, binding, target[0], "c")
    authorize(client, db)
    body = maintain(("result", first, target, None))
    request = WorkRequest.model_validate(budgets.CONTEXT | body)
    manager = Operations(db)
    with monkeypatch.context() as guard:
        guard.setattr(storage, "open_read", lambda *_: pytest.fail("read at admission"))
        ticket, _ = manager.register(g.ctx(), request, Ticket.model_validate)
        with db.transaction() as tx:
            fixed = tx.execute(
                "SELECT specification FROM runtime.run WHERE id=%s", (ticket.runRef,)
            ).fetchone()[0]
            frozen = evaluations.Evaluation.model_validate(fixed)
            assert frozen.inputs[0].revision == UUID(model)
            paths = evaluations.input_dependencies(
                tx, db, g.ctx(), frozen, port="result"
            )
            assert paths == {frozen.inputs[0].source: frozenset({("v",)})}
    a.adopt(client, *target, a.part(second))
    manager.perform(ticket.taskRef, ticket.runRef)
    state = get(client, f"runs/{ticket.runRef}")
    assert state["status"] == "failed" and state["reason"] == "selection_conflict"
    assert state["remaining"] == ["result"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (0,)


def test_independent_adoption_targets_required_before_acceptance(client, db):
    binding, model = a.setup(client, db)
    target = a.create(client, model)
    first, _ = source(client, binding, target[0], "aa")
    authorize(client, db)
    duplicate = maintain(("left", first, target, None), ("right", first, target, None))
    assert (
        put(client, "tasks", duplicate, status=422)["reason"]
        == "independent_targets_required"
    )
    invalid = maintain(("first", first, target, None))
    invalid["evaluation"]["outputs"][0]["mode"] = "inline"
    invalid["evaluation"]["outputs"][0].pop("adopt")
    assert (
        put(client, "tasks", invalid, status=422)["reason"]
        == "independent_targets_required"
    )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.task").fetchone() == (0,)


def test_unchanged_fields_do_not_override_a_new_quality_requirement(client, db):
    binding, model = a.setup(client, db)
    target = a.create(client, model)
    first, _ = source(client, binding, target[0], "ab")
    authorize(client, db)
    request = WorkRequest.model_validate(
        budgets.CONTEXT | maintain(("result", first, target, None))
    )
    manager = Operations(db)
    ticket, _ = manager.register(g.ctx(), request, Ticket.model_validate)
    changed = a.change(client, *target, {})
    assert changed["requirement"] != target[1]["requirement"]
    manager.perform(ticket.taskRef, ticket.runRef)
    state = get(client, f"tasks/{ticket.taskRef}")
    assert state["status"] == "failed" and state["reason"] == "requirement_conflict"
    assert not state["outputs"]


def test_reuse_tracks_only_live_rules_and_distinguishes_missing_parameter_from_null():
    def port(key):
        return (key, str(uuid4()), (str(uuid4()), {"requirement": str(uuid4())}), None)

    body = maintain(port("left"), port("right"))["evaluation"]
    definition = body["definition"]
    definition["parameters"] = [
        {
            "key": "param",
            "spec": {"value": {"type": "text"}, "required": False, "nullable": True},
        }
    ]
    definition["nodes"][1]["ports"][0]["outputs"][0]["expr"] = {"parameter": "param"}

    def rules(key):
        return operations_maintenance._rules(
            evaluations.Evaluation.model_validate(body), key
        )

    left, right = rules("left"), rules("right")
    body["parameters"] = {"param": None}
    assert left == rules("left") and right != rules("right")
    right = rules("right")
    definition["nodes"][1]["ports"][0]["distinct"] = True
    assert left == rules("left") and right != rules("right")


def test_collection_rechecks_original_read_access_on_inspection_and_collection(
    client, db
):
    binding, model = a.setup(client, db)
    target = a.create(client, model)
    first, grant = source(client, binding, target[0], "aba")
    authorize(client, db)
    body = maintain(("data", first, target, None))
    body["action"] = "evaluate"
    body["evaluation"]["outputs"] = [{"key": "data"}]
    ticket = work.submit(client, body)
    path = "tasks/" + ticket["taskRef"]
    detail = get(client, path)
    assert detail["status"] == "completed", detail
    ref = detail["outputs"][0]["resultRef"]
    claim = {"kind": "result", "resultRef": ref}
    delivery = put(client, "deliveries", claim)
    assert sorted(row["v"] for row in delivery["outputs"][0]["rows"]) == list("aab")
    g.change(client, grant, None)
    updated = get(client, path)
    assert updated["status"] == "completed" and not updated["outputs"][0]["available"]
    assert updated["outputs"][0]["unavailableReason"] == "unavailable"
    assert not updated["outputs"][0].get("resultRef")
    put(client, "deliveries", claim, status=404)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (1,)


def launch(client, body):
    ticket = work.submit(client, body)
    status = get(client, "runs/" + ticket["runRef"])
    assert status["status"] == "completed", status
    return status


def continue_with(client, prior, body):
    targets = {v["port"]: v["selectionRef"] for v in prior["outputs"]}
    for output in body["evaluation"]["outputs"]:
        output["adopt"]["previous"] = targets[output["key"]]
    receipt = put(
        client,
        "tasks/" + prior["taskRef"] + "/runs",
        {
            "expectedRun": prior["runRef"],
            "expiresAt": body["expiresAt"],
            "evaluation": body["evaluation"],
        },
        status=202,
    )
    state = get(client, "runs/" + receipt["runRef"])
    assert state["status"] == "completed", (
        state["runNumber"],
        state["reason"],
        state["remaining"],
    )
    return state


def collect(client, ref):
    return put(client, "deliveries", {"kind": "result", "resultRef": ref})["outputs"][
        0
    ]["rows"]


def test_withdrawal_after_adoption_stops_reuse_and_collection_without_new_work(
    client, db
):
    binding, model = a.setup(client, db)
    target = a.create(client, model)
    source_ref, _ = source(client, binding, target[0], "abc")
    authorize(client, db)
    lineage.authorize(client)
    budget = budgets.create_budget(
        client, amount="3", kind="evaluation", maxConcurrency=None
    )
    body = maintain(("data", source_ref, target, None))
    prior = launch(client, body)
    output = prior["outputs"][0]
    claim = {"kind": "result", "resultRef": output["resultRef"]}
    provided = put(client, "deliveries", claim)
    order = lineage.stop(client, source_ref, {"path": ["v"]})
    inventory = lineage.inventory(client, order)
    assert inventory["pendingExternal"] == 1
    assert inventory["items"][0]["deliveryRef"] == provided["deliveryRef"]
    path = "tasks/" + prior["taskRef"]
    state = get(client, path)
    assert state["status"] == "completed"
    assert not state["outputs"][0]["available"]
    assert not state["outputs"][0].get("resultRef")
    put(client, "deliveries", claim, status=403)
    body["evaluation"]["outputs"][0]["adopt"]["previous"] = output["selectionRef"]
    put(
        client,
        path + "/runs",
        {
            "expectedRun": prior["runRef"],
            "expiresAt": body["expiresAt"],
            "evaluation": body["evaluation"],
        },
        status=403,
    )
    assert budgets.balance(client, budget)["available"] == "2"
    with db.transaction() as tx:
        assert (
            tx.execute("""SELECT (SELECT count(*) FROM runtime.run),
                               (SELECT count(*) FROM computation.result),
                               (SELECT count(*) FROM storage.adoption),
                               (SELECT count(*) FROM service.handoff),
                               (SELECT count(*) FROM service.delivery)""").fetchone()
            == (1, 1, 1, 1, 1)
        )


def test_maintain_changed_inputs_and_rules_compare_with_full_recalculation(client, db):
    binding, model = a.setup(client, db)
    left, right = a.create(client, model), a.create(client, model, key="Y")
    fixed, _ = source(client, binding, left[0], "xx")
    original, _ = source(client, binding, right[0], "ab")
    added, _ = source(client, binding, right[0], ["a", " b", "b", "c"])
    removed, _ = source(client, binding, right[0], "ca")
    authorize(client, db)

    def request(right_ref):
        body = maintain(("left", fixed, left, None), ("right", right_ref, right, None))
        definition = body["evaluation"]["definition"]
        definition["nodes"].append(
            {"key": "guard", "ports": [{"key": "ok", "expr": {"literal": True}}]}
        )
        for out in definition["outputs"]:
            out["requires"] = [{"node": "guard", "port": "ok"}]
        return body

    independent = request(str(uuid4()))["evaluation"]
    independent["outputs"] = [{"key": "left"}]
    delivered = put(client, "evaluations", {"evaluation": independent})
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT submission_id FROM service.delivery_input WHERE delivery_id=%s",
            (delivered["deliveryRef"],),
        ).fetchall() == [(UUID(fixed),)]
    first = launch(client, request(original))
    kept, changed = first["outputs"]
    assert not kept["reused"] and not changed["reused"]
    assert kept["selectionRef"] and changed["selectionRef"]
    previous = first
    for ref, values, trim in (
        (added, [" b", "a", "b", "c"], False),
        (added, list("abbc"), True),
        (removed, list("ac"), True),
    ):
        body = request(ref)
        if trim:
            body["evaluation"]["definition"]["nodes"][1]["ports"][0]["outputs"][0][
                "expr"
            ] = {"op": "trim", "args": [["v"]]}
        current = continue_with(client, previous, body)
        same, fresh = current["outputs"]
        assert same == kept | {"reused": True}
        assert (
            not fresh["reused"]
            and fresh["selectionRef"] != previous["outputs"][1]["selectionRef"]
        )
        actual = collect(client, fresh["resultRef"])
        assert sorted(row["v"] for row in actual) == values
        # 相同计算作为独立普通任务只取受影响端，逐行核实维护结果。
        body["evaluation"]["outputs"] = [{"key": "right"}]
        rebuilt = launch(
            client,
            {
                "action": "evaluate",
                "expiresAt": work.expiry(),
                "evaluation": body["evaluation"],
            },
        )
        assert collect(client, rebuilt["outputs"][0]["resultRef"]) == actual
        previous = current
    # 消重改变粒度。即使当前样本恰好没有重复，也不能按原目标解释。
    invalid = request(removed)
    invalid["evaluation"]["definition"]["nodes"][1]["ports"][0]["distinct"] = True
    for item, output in zip(
        invalid["evaluation"]["outputs"], previous["outputs"], strict=True
    ):
        item["adopt"]["previous"] = output["selectionRef"]
    attempt = put(
        client,
        "tasks/" + previous["taskRef"] + "/runs",
        {
            "expectedRun": previous["runRef"],
            "expiresAt": invalid["expiresAt"],
            "evaluation": invalid["evaluation"],
        },
        status=202,
    )
    failure = get(client, "runs/" + attempt["runRef"])
    assert failure["status"] == "failed" and failure["reason"] == "incompatible_input"
    assert failure["remaining"] == ["right"]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM computation.maintenance"
        ).fetchone() == (5,)
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (5,)
        anchors = tx.execute(
            """SELECT DISTINCT origin_run FROM runtime.run_output WHERE origin_run IS NOT NULL"""
        ).fetchall()
        assert anchors == [(UUID(first["runRef"]),)]


def test_failure_after_real_adoption_rolls_back_only_unconfirmed_port(
    client, db, monkeypatch
):
    binding, model = a.setup(client, db)
    left, right = a.create(client, model), a.create(client, model, key="Y")
    fixed, _ = source(client, binding, left[0], "xx")
    change, _ = source(client, binding, right[0], "ab")
    authorize(client, db)
    original = operations_maintenance.confirm

    def cut(tx, request, port, ref, basis):
        original(tx, request, port, ref, basis)
        if port == "right":
            assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (
                2,
            )
            raise RuntimeConflict("commit_interrupted")

    monkeypatch.setattr(operations_maintenance, "confirm", cut)
    receipt = work.submit(
        client, maintain(("left", fixed, left, None), ("right", change, right, None))
    )
    state = get(client, "runs/" + receipt["runRef"])
    assert state["status"] == "failed" and state["reason"] == "commit_interrupted"
    assert state["remaining"] == ["right"]
    assert [x["port"] for x in state["outputs"]] == ["left"]
    with db.transaction() as tx:
        assert tx.execute("SELECT dataset_id FROM storage.adoption").fetchall() == [
            (UUID(left[0]),)
        ]
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (1,)
        assert tx.execute(
            "SELECT count(*) FROM computation.maintenance"
        ).fetchone() == (1,)


@pytest.mark.parametrize("independent", [False, True])
def test_independent_mode_still_confirms_unaffected_port_after_stale_target(
    client, db, independent
):
    binding, model = a.setup(client, db)
    left, right = a.create(client, model), a.create(client, model, key="Y")
    old, _ = source(client, binding, left[0], "x")
    new, _ = source(client, binding, right[0], "z")
    intervening, _ = source(client, binding, left[0], "y")
    authorize(client, db)
    account = budgets.create_budget(
        client, amount="2", kind="evaluation", maxConcurrency=None
    )
    body = maintain(("left", old, left, None), ("right", new, right, None))
    body["evaluation"]["independent"] = independent
    request = WorkRequest.model_validate(budgets.CONTEXT | body)
    manager = Operations(db)
    ticket, _ = manager.register(g.ctx(), request, Ticket.model_validate)
    a.adopt(client, *left, a.part(intervening))
    manager.perform(ticket.taskRef, ticket.runRef)
    manager.perform(ticket.taskRef, ticket.runRef)
    state = get(client, f"runs/{ticket.runRef}")
    assert state["status"] == "failed" and state["reason"] == "selection_conflict"
    assert state["attempts"][0]["actual"] == "0"
    if independent:
        assert state["remaining"] == ["left"]
        assert [a["outcome"] for a in state["attempts"]] == [
            "selection_conflict",
            "produced",
        ]
        assert collect(client, state["outputs"][0]["resultRef"]) == [{"v": "z"}]
    else:
        assert state["remaining"] == ["left", "right"] and not state["outputs"]
    assert budgets.balance(client, account)["settled"] == str(int(independent))


def test_filter_only_change_reintroduces_previously_excluded_members(client, db):
    binding, model = a.setup(client, db)
    target = a.create(client, model)
    ref = a.submit_values(client, binding, ["old", "new", "new"])
    a.permit(
        client,
        ref,
        target[0],
        project=[["v"]],
        describe=[["v"]],
        disclose=[["v"]],
        recipient="user",
        filters=[{"path": ["v"], "op": "eq", "value": v} for v in ("old", "new")],
    )
    authorize(client, db)

    def filtered(value):
        body = maintain(("selected", ref, target, None))
        body["evaluation"]["definition"]["nodes"][0]["ports"][0]["predicate"] = {
            "op": "eq",
            "args": [["v"], {"literal": value}],
        }
        return body

    previous = launch(client, filtered("old"))
    assert collect(client, previous["outputs"][0]["resultRef"]) == [{"v": "old"}]
    current = continue_with(client, previous, filtered("new"))
    output = current["outputs"][0]
    assert (
        not output["reused"]
        and output["selectionRef"] != previous["outputs"][0]["selectionRef"]
    )
    rows = collect(client, output["resultRef"])
    assert rows == [{"v": "new"}] * 2
    evaluation = filtered("new")["evaluation"]
    evaluation["outputs"] = [{"key": "selected"}]
    direct = put(client, "evaluations", {"evaluation": evaluation})
    assert direct["outputs"][0]["rows"] == rows


def test_late_members_replace_only_their_destination_partition(client, db):
    binding, model = a.setup(client, db)
    target = a.create(client, model, partitions=["early", "recent"])
    initial, _ = source(client, binding, target[0], "a")
    recent, _ = source(client, binding, target[0], "b")
    late, _ = source(client, binding, target[0], "aa")
    authorize(client, db)
    account = budgets.create_budget(
        client, kind="evaluation", amount="3", maxConcurrency=None
    )

    def windows(early):
        body = maintain(
            ("early", early, target, None), ("recent", recent, target, None)
        )
        for port in body["evaluation"]["outputs"]:
            port["adopt"]["scopeKey"] = port["key"]
        return body

    first = launch(client, windows(initial))
    changed = continue_with(client, first, windows(late))
    early, reused = changed["outputs"]
    assert not early["reused"] and reused == first["outputs"][1] | {"reused": True}
    assert collect(client, early["resultRef"]) == [{"v": "a"}] * 2
    assert collect(client, reused["resultRef"]) == [{"v": "b"}]
    same = continue_with(client, changed, windows(late))
    assert all(o["reused"] for o in same["outputs"])
    assert collect(client, same["outputs"][1]["resultRef"]) == [{"v": "b"}]
    changed_again = windows(initial)
    for requested, prior in zip(
        changed_again["evaluation"]["outputs"], same["outputs"], strict=True
    ):
        requested["adopt"]["previous"] = prior["selectionRef"]
    ticket = put(
        client,
        "tasks/" + same["taskRef"] + "/runs",
        {
            "expectedRun": same["runRef"],
            "evaluation": changed_again["evaluation"],
            "expiresAt": changed_again["expiresAt"],
        },
        status=202,
    )
    deferred = get(client, "runs/" + ticket["runRef"])
    assert deferred["status"] == "deferred" and deferred["reason"] == "budget_exhausted"
    assert not deferred["attempts"] and not deferred["outputs"]
    bill = budgets.balance(client, account)
    assert bill["settled"] == "3" and bill["pending"] == bill["available"] == "0"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.usage").fetchone() == (3,)
        heads = storage.heads(tx, UUID(target[0]))
        assert heads["early"].selection == UUID(early["selectionRef"])
        assert heads["recent"].selection == UUID(first["outputs"][1]["selectionRef"])


def test_readable_saved_result_does_not_mask_an_unavailable_adoption(client, db):
    binding, model = a.setup(client, db)
    target = a.create(client, model)
    ref, _ = source(client, binding, target[0], "ab")
    authorize(client, db)
    body = maintain(("output", ref, target, None))
    initial = launch(client, body)
    saved = initial["outputs"][0]
    with db.transaction() as tx:
        assert (
            tx.execute(
                """UPDATE storage.representation c SET layout='offline' FROM storage.adoption a
               WHERE a.id=%s AND a.revision_id=c.content_id AND c.active""",
                (saved["selectionRef"],),
            ).rowcount
            == 1
        )
    assert collect(client, saved["resultRef"]) == [{"v": "a"}, {"v": "b"}]
    refreshed = continue_with(client, initial, body)["outputs"][0]
    assert (
        not refreshed["reused"] and refreshed["selectionRef"] != saved["selectionRef"]
    )
    with db.transaction() as tx:
        head = storage.heads(tx, UUID(target[0]))[""]
        assert head.selection == UUID(refreshed["selectionRef"])
        assert tx.execute(
            """SELECT layout FROM storage.representation WHERE active AND content_id=%s""",
            (head.content,),
        ).fetchone() == ("jsonb-v1",)


@pytest.mark.parametrize("action", ["evaluate", "maintain"])
def test_revoked_before_evaluation_releases_the_whole_reservation(
    client, db, monkeypatch, action
):
    binding, model = a.setup(client, db)
    target = a.create(client, model)
    first, grant = source(client, binding, target[0], "xy")
    authorize(client, db)
    account = budgets.create_budget(
        client, amount="1", kind="evaluation", maxConcurrency=None
    )
    body = maintain(("out", first, target, None))
    body["action"] = action
    if action == "evaluate":
        body["evaluation"]["outputs"] = [{"key": "out"}]
    request = WorkRequest.model_validate(budgets.CONTEXT | body)
    manager = Operations(db)
    ticket, _ = manager.register(g.ctx(), request, Ticket.model_validate)
    g.change(client, grant, None)
    monkeypatch.setattr(
        evaluations, "run", lambda *_: pytest.fail("evaluation started")
    )
    manager.perform(ticket.taskRef, ticket.runRef)
    detail = get(client, f"runs/{ticket.runRef}")
    assert detail["status"] == "failed" and not detail["outputs"]
    assert detail["attempts"][0]["actual"] == "0"
    assert budgets.balance(client, account)["settled"] == "0"


def test_first_maintenance_executes_the_same_prepared_port(client, db, monkeypatch):
    binding, model = a.setup(client, db)
    target = a.create(client, model)
    first, _ = source(client, binding, target[0], "xy")
    authorize(client, db)
    request = WorkRequest.model_validate(
        budgets.CONTEXT | maintain(("out", first, target, None))
    )
    manager = Operations(db)
    ticket, _ = manager.register(g.ctx(), request, Ticket.model_validate)
    prepared = []
    prepare, run = evaluations.prepare, evaluations.run

    def remember(*args, **kwargs):
        call = prepare(*args, **kwargs)
        prepared.append(call)
        return call

    def execute(tx, db, call, ctx):
        assert len(prepared) == 1 and call is prepared[0]
        return run(tx, db, call, ctx)

    with monkeypatch.context() as guard:
        guard.setattr(evaluations, "prepare", remember)
        guard.setattr(evaluations, "run", execute)
        manager.perform(ticket.taskRef, ticket.runRef)
    assert get(client, f"runs/{ticket.runRef}")["status"] == "completed"


def test_maintained_file_withdrawal_counts_only_sent_source_positions(client, db):
    from suliu.api import create_app
    from suliu.service_api import service_routes

    from . import test_files as files
    from . import test_lifecycle as life
    from . import test_managed as managed

    binding, model = a.setup(client, db)
    target = a.create(client, model)
    values = ("a", "b")
    ref, _ = source(client, binding, target[0], values)
    authorize(client, db)
    run = launch(client, maintain(("out", ref, target, None)))
    g.grant(
        client,
        "dataset",
        target[0],
        files.READ
        | {"actions": ["list", "verify_delivery", "export"], "recipient": "viewer"},
        token="viewer",
    )
    lineage.authorize(client)
    life.officer(client)
    body = managed.request(client, target[0])
    app = create_app(
        db.settings, authenticate=g.identify, routes=[service_routes(files=True)]
    )
    with g.TestClient(app) as api:
        first = files.request(api, body, token="viewer", width=1)
        delivery = first["deliveryRef"]
        assert first["contents"][0]["selection"] == run["outputs"][0]["selectionRef"]
        assert first["volume"]["volumeCount"] == 2
        # 原样投影不承诺顺序，按首卷实值确定原提交位置。
        (row,) = first["result"]
        sent = values.index(row["out"])
        order = lineage.stop(client, ref, {"position": 1 - sent})
        page = lineage.inventory(client, order)
        assert page["matched"] == page["notSent"] == 1
        assert page["provided"] == 0
        assert page["pendingExternal"] == page["pendingTransmission"] == 0
        (unsent,) = page["items"]
        assert unsent["deliveryRef"] == delivery and unsent["providedMembers"] == 0
        assert unsent["evidence"] is None and unsent["pending"] is None
        (actual,) = lineage.trace(client, ref, scope={"position": sent})["items"]
        assert actual["deliveryRef"] == delivery and actual["providedMembers"] == 1
        assert actual["evidence"] == "L0" and actual["file"]["confirmed"] == [0]
        rejected = life.verify(
            client,
            order,
            {
                "kind": "external",
                "holder": "viewer",
                "delivery": delivery,
                "outcome": "erased",
                "observedAt": order["effectiveAt"],
                "evidence": "wrong scope",
            },
            status=409,
        )
        assert rejected["reason"] == "unconfirmed_delivery"
        files.request(
            api, body, token="viewer", resume=files.resume(delivery, 1, 0), status=403
        )
        progress = get(api, "deliveries/" + delivery, token="viewer")["file"]
        assert progress["confirmed"] == [0] and progress["missing"] == [1]


@pytest.mark.parametrize("crossing", [False, True])
def test_maintained_product_separates_known_and_unresolved_positions(
    client, db, crossing
):
    from suliu.api import create_app
    from suliu.service_api import service_routes

    from . import test_files as files
    from . import test_lifecycle as life
    from . import test_releases as releases
    from . import test_service_targets as targets
    from . import test_supply as supply

    binding, model = a.setup(client, db)
    plain = a.create(client, model)
    filtered = a.create(client, model, key="Y")
    destinations = {"all": plain, "selected": filtered}
    values = ("new", "old", "other", "new") if crossing else ("new", "old", "other")
    ref = a.submit_values(client, binding, values)
    a.permit(
        client,
        ref,
        plain[0],
        filtered[0],
        project=[["v"]],
        describe=[["v"]],
        disclose=[["v"]],
        recipient="user",
        filters=[{"path": ["v"], "op": "eq", "value": "new"}],
    )
    authorize(client, db)
    body = maintain(("all", ref, plain, None), ("selected", ref, filtered, None))
    body["evaluation"]["definition"]["nodes"][1]["ports"][0]["predicate"] = {
        "op": "eq",
        "args": [["v"], {"literal": "new"}],
    }
    run = launch(client, body)
    selections = {o["port"]: o["selectionRef"] for o in run["outputs"]}
    targets.grant(client, "domain", None, "register_product")
    items = []
    for port, (dataset, base) in destinations.items():
        adopted = get(
            client,
            f"datasets/{dataset}/adoptions",
            requirement=base["requirement"],
            output=port,
        )
        assert adopted["selection"] == selections[port]
        items.append({"port": port, "content": adopted["content"]})
        targets.grant(client, "dataset", dataset, "bind_asset")
        supply.permit(client, dataset)

    contract = targets.service(client, model, ports=tuple(destinations))
    terms = targets.terms(contract, plain[0])
    terms["scopes"] = [
        {"purpose": "use", "recipient": "owner", "validFrom": "2021-01-01T00:00:00Z"}
    ]
    terms["bindings"] = [
        {"port": port, "source": {"kind": "dataset", "ref": dataset}}
        for port, (dataset, _) in destinations.items()
    ]
    product = targets.call(client, "products", serviceKey="pair", commitment=terms)[
        "product"
    ]
    supply.permit(client, product, "product")
    g.grant(
        client,
        "product",
        product,
        {
            "actions": ["query_supply", "verify_delivery", "export"],
            "recipient": "owner",
            "supply": [
                {"scopeKey": "main", "port": p, "revision": model, "fields": [["v"]]}
                for p in destinations
            ],
        },
        token="owner",
    )
    candidate = releases.prepare(
        client,
        product,
        None,
        target={"kind": "product", "ref": product, "version": 1},
        supply=supply.WINDOW,
        items=items,
    )
    releases.choose(client, candidate["manifest"]["release"])
    query = supply.request(client, product, "product")
    assert [item["port"] for item in query["inputs"]] == list(destinations)
    lineage.authorize(client)
    app = create_app(
        db.settings, authenticate=g.identify, routes=[service_routes(files=True)]
    )
    with g.TestClient(app) as api:
        first = files.request(api, query, token="owner", width=5 if crossing else 1)
    projected, selected = first["outputs"]
    if crossing:
        # 同一已发卷跨两个端。第一端可追溯，筛选端另一卷尚未领。
        assert len(projected["result"]) == 4 and len(selected["result"]) == 1
        life.officer(client)
        order = lineage.stop(client, ref, {"position": 1})
        page = lineage.inventory(client, order)
        assert page["matched"] == page["provided"] == page["pendingExternal"] == 1
        assert page["pendingTransmission"] == page["unconfirmed"] == 1
        (item,) = page["items"]
        assert item["providedMembers"] == 1 and item["evidence"] == "L0"
        assert "member_correspondence" in item["missing"]
        refused = life.verify(
            client,
            order,
            {
                "kind": "external",
                "holder": "owner",
                "delivery": first["deliveryRef"],
                "outcome": "erased",
                "observedAt": order["effectiveAt"],
                "evidence": "unresolved scope",
            },
            status=409,
        )
        assert refused["reason"] == "unconfirmed_delivery"
        return
    assert first["volume"]["volumeCount"] == 4
    (row,) = projected["result"]
    assert selected["result"] == []
    sent = values.index(row["x0"])

    # 筛选端没有发卷，不能让投影端的已发位置降为待核。
    order = lineage.stop(client, ref, {"position": sent})
    page = lineage.inventory(client, order)
    assert page["matched"] == page["provided"] == page["pendingExternal"] == 1
    assert page["pendingTransmission"] == page["unconfirmed"] == 0
    (item,) = page["items"]
    assert item["deliveryRef"] == first["deliveryRef"] and item["providedMembers"] == 1
    assert item["evidence"] == "L0" and item["pending"] == "external_disposition"
    assert "member_correspondence" not in item["missing"]
    assert item["file"]["confirmed"] == [0] and item["file"]["pending"] == []
    for position in range(len(values)):
        if position == sent:
            continue
        order = lineage.stop(client, ref, {"position": position})
        page = lineage.inventory(client, order)
        assert page["matched"] == page["notSent"] == 1
        assert page["provided"] == page["pendingExternal"] == 0
        assert page["pendingTransmission"] == 0
        (item,) = page["items"]
        assert item["deliveryRef"] == first["deliveryRef"]
        assert item["providedMembers"] == 0 and item["pending"] is None
        assert "member_correspondence" not in item["missing"]
