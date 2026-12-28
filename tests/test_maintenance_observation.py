"""M2 按确定输入端核实计划、维护、全量复算、用量及正式采用边界。"""

from uuid import UUID, uuid4

import pytest

from suliu.model.registry import DefinitionError, Domain, get_revision

from . import test_runtime_inputs as inputs
from . import test_runtime_maintenance as m
from .test_feedback import put
from .test_service import get

base_db, db, client = m.base_db, m.db, m.client


def test_issued_model_read_sharing_stays_in_transaction_and_domain(client, db):
    _, model = m.a.setup(client, db)
    revision = UUID(model)
    domain = m.g.A
    with db.transaction() as tx:
        first = get_revision(tx, domain, revision)
        before = db.statements
        assert get_revision(tx, domain, revision) == first
        assert db.statements == before
        assert get_revision(tx, domain, revision, change=True) == first
        assert db.statements == before + 1
        for other in (
            Domain(domain.organization, "another"),
            Domain("other", domain.key),
        ):
            with pytest.raises(DefinitionError, match="not_found"):
                get_revision(tx, other, revision)
    with db.transaction() as tx:
        before = db.statements
        assert get_revision(tx, domain, revision) == first
        assert db.statements == before + 1


def windows(target, left, right, prior=None):
    body = m.maintain(("early", left, target, None), ("recent", right, target, None))
    for port in body["evaluation"]["outputs"]:
        port["adopt"]["scopeKey"] = port["key"]
        if prior:
            port["adopt"]["previous"] = next(
                o["selectionRef"] for o in prior["outputs"] if o["port"] == port["key"]
            )
    if prior:
        body.update(taskRef=prior["taskRef"], expectedRun=prior["runRef"])
    return body


def test_partial_maintenance_and_pinned_recomputation_account_for_actual_work(
    client, db
):
    source, model = m.a.setup(client, db)
    target = m.a.create(client, model, partitions=["early", "recent"])
    early, _ = m.source(client, source, target[0], "a")
    recent, _ = m.source(client, source, target[0], "b")
    late, _ = m.source(client, source, target[0], "aab")
    m.authorize(client, db)
    budget = m.budgets.create_budget(client, kind="evaluation", maxConcurrency=None)
    before = windows(target, early, recent)
    initial = put(client, "tasks/maintenance-preview", before)
    assert [p["reason"] for p in initial["ports"]] == ["initial", "initial"]
    with db.transaction() as tx:
        for name in [
            "runtime.run",
            "runtime.attempt",
            "storage.adoption",
            "service.delivery",
        ]:
            assert not tx.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
    first = m.launch(client, before)
    proposal = windows(target, late, recent, first)
    changed, kept = put(client, "tasks/maintenance-preview", proposal)["ports"]
    assert (changed["scopeKey"], changed["action"], changed["reason"]) == (
        "early",
        "recompute",
        "changed_inputs",
    )
    assert [b["role"] for b in changed["inputs"]] == ["early"]
    assert (kept["action"], kept["reason"]) == ("reuse", "unchanged")
    second = m.continue_with(client, first, windows(target, late, recent))
    assert second["outputs"][1]["reused"]
    assert (
        put(client, "tasks/maintenance-preview", proposal, status=409)["reason"]
        == "run_conflict"
    )
    history = "tasks/" + first["taskRef"] + "/runs"
    page = get(client, history, limit=1)
    assert page["nextBefore"] == 2
    (last,) = page["items"]
    assert (last["portCount"], last["reused"], last["confirmed"]) == (2, 1, 2)
    assert last["usage"][0]["actual"] == "1" and last["usage"][0]["pending"] == 0
    prior = get(client, history, before=page["nextBefore"])
    assert (
        prior["items"][0]["runRef"] == first["runRef"] and prior["nextBefore"] is None
    )
    assert m.budgets.balance(client, budget)["settled"] == "3"
    again = put(
        client,
        f"runs/{second['runRef']}/recomputations",
        {"expiresAt": m.work.expiry(), "port": "early"},
        status=202,
    )
    assert again["action"] == "evaluate"
    (actual,) = get(client, "runs/" + again["runRef"])["outputs"]
    assert not actual["reused"] and not actual.get("selectionRef")
    assert m.collect(client, actual["resultRef"]) == m.collect(
        client, second["outputs"][0]["resultRef"]
    )
    assert m.budgets.balance(client, budget)["settled"] == "4"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone()[0] == 3
        assert not tx.execute("SELECT count(*) FROM service.selection").fetchone()[0]
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone()[0] == 2


def test_refresh_and_historical_calculation_leave_actual_supply_pinned(client, db):
    from . import test_supply as supply

    binding, model = m.a.setup(client, db)
    target = m.a.create(client, model)
    dataset, contract = target
    one, _ = m.source(client, binding, dataset, ["old"])
    two, _ = m.source(client, binding, dataset, ["new"])
    m.authorize(client, db)
    first = m.launch(client, m.maintain(("main", one, target, None)))
    old = get(
        client,
        f"datasets/{dataset}/adoptions",
        requirement=contract["requirement"],
        output="main",
    )
    supply.permit(client, dataset)
    supply.consumer(client, dataset, model)
    published = supply.publish(client, dataset, old["content"])
    second = m.continue_with(client, first, m.maintain(("main", two, target, None)))
    assert second["outputs"][0]["selectionRef"] != old["selection"]
    ticket = put(
        client,
        f"runs/{first['runRef']}/recomputations",
        {"expiresAt": m.work.expiry(), "port": "main"},
        status=202,
    )
    (output,) = get(client, "runs/" + ticket["runRef"])["outputs"]
    assert not output.get("selectionRef")
    current = get(
        client,
        f"datasets/{dataset}/adoptions",
        previous=old["selection"],
        requirement=contract["requirement"],
        output="main",
    )
    assert current["selection"] == second["outputs"][0]["selectionRef"]
    get(
        client,
        f"datasets/{dataset}/adoptions",
        previous=current["selection"],
        requirement=contract["requirement"],
        output="main",
        status=404,
    )
    delivery = supply.query(client, supply.request(client, dataset), token="owner")
    assert delivery["outputs"][0]["result"] == [{"x0": "old"}]
    receipt = get(client, "deliveries/" + delivery["deliveryRef"], token="owner")
    assert receipt["supplySelection"] == published["selection"]
    assert m.collect(client, output["resultRef"]) == m.collect(
        client, first["outputs"][0]["resultRef"]
    )


def test_preview_follows_changed_live_expression_without_opening_members(
    client, db, monkeypatch
):
    binding, model = m.a.setup(client, db)
    target = m.a.create(client, model, partitions=["early", "recent"])
    ref, grant = m.source(client, binding, target[0], [" aa "])
    m.authorize(client, db)
    prior = m.launch(client, windows(target, ref, ref))
    request = windows(target, ref, ref, prior)
    first = request["evaluation"]["definition"]["nodes"][0]["ports"][0]
    first["outputs"][0]["expr"] = {"op": "trim", "args": [["v"]]}
    with monkeypatch.context() as guard:
        guard.setattr(
            m.storage,
            "open_read",
            lambda *a, **k: pytest.fail("preview requested members"),
        )
        changed, same = put(client, "tasks/maintenance-preview", request)["ports"]
    assert changed["reason"] == "changed_calculation"
    assert changed["inputs"][0]["paths"] == [["v"]]
    assert same["action"] == "reuse"
    m.g.change(client, grant, None)
    put(client, "tasks/maintenance-preview", request, status=404)


def test_work_history_and_recomputation_never_expand_a_delegation(client, db):
    source, model = m.a.setup(client, db)
    target = m.a.create(client, model)
    ref, grant = m.source(client, source, target[0], "ab")
    m.authorize(client, db)
    task = m.launch(client, m.maintain(("one", ref, target, None)))
    history = f"tasks/{task['taskRef']}/runs"
    lookup = f"runs/{task['runRef']}/recomputations"
    replay = {"expiresAt": m.work.expiry(), "port": "one"}
    m.g.grant(client, "domain", None, {"actions": m.work.RIGHTS}, token="agent")
    get(client, history, token="agent", status=404)
    put(client, lookup, replay, token="agent", status=404)
    put(client, lookup, replay | {"port": "missing"}, status=404)
    assert get(client, history)["items"][0]["usage"] == []
    m.g.change(client, grant, None)
    put(client, lookup, replay, status=404)
    assert "resultRef" not in str(get(client, history))
    get(client, f"tasks/{uuid4()}/runs", status=404)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.task").fetchone()[0] == 1


def test_all_partition_dependency_and_scoped_dependency_diverge_after_late_data(
    client, db
):
    binding, model = m.a.setup(client, db)
    src, identity = m.a.create(client, model, partitions=["early", "recent"])
    target = m.a.create(client, model, key="output", partitions=["early", "recent"])
    fields = [["v"]]
    inputs.virtual.replace_actions(
        client,
        db,
        src,
        ["adopt", "verify_quality", "list"],
        read=fields,
        project=fields,
        expression=fields,
        describe=fields,
        disclose=fields,
        count=True,
        recipient="user",
    )
    with db.transaction() as tx:
        previous = tx.execute(
            "SELECT id FROM governance.grant_record WHERE subject='user' AND permissions->'actions' ? 'register_dataset'"
        ).fetchone()[0]
    m.g.change(client, str(previous), None)
    m.g.grant(client, "domain", None, {"actions": m.work.RIGHTS + ["trace"]})

    def adopt(key, values, expected=None):
        incoming, _ = m.source(client, binding, src, values)
        return m.a.adopt(
            client,
            src,
            identity | {"scopeKey": key, "expectedSelection": expected},
            m.a.part(incoming),
        )

    old = adopt("early", "xy")
    adopt("recent", "p")

    def spec(prior=None):
        body = windows(target, None, None, prior)
        for i, item in enumerate(body["evaluation"]["inputs"]):
            item["target"] = {"kind": "dataset", "ref": src}
            if i:
                item["target"]["scopeKey"] = "recent"
        return body

    snapshot = put(client, "tasks/maintenance-preview", spec())
    assert [i["trackedPartitions"] for i in snapshot["ports"]] == [2, 1]
    original = m.launch(client, spec())
    assert sorted(
        s["v"] for s in m.collect(client, original["outputs"][0]["resultRef"])
    ) == ["p", "x", "y"]
    latest = adopt("early", "xx", old["selection"])
    path = f"datasets/{src}/changes"
    before = get(client, path, scopeKey="early")
    assert [i["port"] for i in before["impact"]["items"]] == ["early"]
    assert before["refreshed"]["items"] == []
    review = put(client, "tasks/maintenance-preview", spec(original))
    assert [i["action"] for i in review["ports"]] == ["recompute", "reuse"]
    second = m.continue_with(client, original, spec())
    after = get(client, path, selection=latest["selection"])
    assert after["impact"]["items"] == []
    assert after["refreshed"]["items"] == [
        {"taskRef": second["taskRef"], "runRef": second["runRef"], "port": "early"}
    ]
    assert second["outputs"][1]["reused"]
    assert sorted(
        r["v"] for r in m.collect(client, second["outputs"][0]["resultRef"])
    ) == ["p", "x", "x"]
    check = put(
        client,
        f"runs/{original['runRef']}/recomputations",
        {"port": "early", "expiresAt": m.work.expiry()},
        status=202,
    )
    result = get(client, f"runs/{check['runRef']}")
    assert sorted(
        r["v"] for r in m.collect(client, result["outputs"][0]["resultRef"])
    ) == ["p", "x", "y"]


def test_virtual_preview_and_replay_share_only_pinned_inputs(client, db):
    body, replace, _, _ = inputs.chain(client, db)
    original = m.launch(client, body)
    original_values = inputs.rows(client, original)
    body["evaluation"]["outputs"][0]["adopt"]["previous"] = original["outputs"][0][
        "selectionRef"
    ]
    (port,) = put(client, "tasks/maintenance-preview", body)["ports"]
    assert port["trackedPartitions"] == 2 and port["action"] == "reuse"
    replace(["u", "z", "z"])
    (changed,) = put(client, "tasks/maintenance-preview", body)["ports"]
    assert changed["reason"] == "changed_inputs"
    check = put(
        client,
        f"runs/{original['runRef']}/recomputations",
        {"port": "copy", "expiresAt": m.work.expiry()},
        status=202,
    )
    result = get(client, f"runs/{check['runRef']}")
    assert inputs.rows(client, result) == original_values
    assert inputs.full(client, body) != original_values
