"""U10 固定同次计算的输出身份。按原受托关系查证，领取另走 U06。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from uuid import UUID

import pytest

from suliu import evaluations
from suliu.computation.plan import CalculationError
from suliu.operations import Operations
from suliu.operations_task_api import Ticket, WorkRequest

from . import test_governance as g
from . import test_runtime_budget as budgets
from .test_feedback import put
from .test_service import get

client = g.client
db = g.db
RIGHTS = [
    "register_work",
    "inspect_work",
    "cancel_work",
    "manage_budget",
    "evaluate",
    "retain",
]


def enable(client):
    g.setup_source(client)
    return g.grant(client, "domain", None, {"actions": RIGHTS})["grant"]


def expiry():
    return (datetime.now(UTC) + timedelta(minutes=20)).isoformat()


def scheduled(*keys, key="request"):
    return {
        "workKey": key,
        "action": "evaluate",
        "expiresAt": expiry(),
        "evaluation": {
            "definition": {
                "nodes": [
                    {
                        "key": "constant",
                        "ports": [
                            {"key": k, "expr": {"literal": i + 7}}
                            for i, k in enumerate(keys)
                        ],
                    }
                ],
                "outputs": [
                    {"key": k, "source": {"node": "constant", "port": k}} for k in keys
                ],
            },
            "outputs": [{"key": k} for k in keys],
        },
    }


def submit(client, body):
    return put(client, "tasks", body, status=202)


def test_keyed_acceptance_status_recalculation_and_actual_retrieval(client, db):
    enable(client)
    body = scheduled("value")
    accepted = submit(client, body)
    task, run = accepted["taskRef"], accepted["runRef"]
    assert accepted["status"] == "queued"
    assert get(client, "tasks", action="evaluate", workKey="request")["taskRef"] == task
    get(client, "tasks", status=422)
    g.grant(client, "domain", None, {"actions": ["inspect_work"]}, token="agent")
    get(
        client, "tasks", action="evaluate", workKey="request", token="agent", status=404
    )
    get(client, "runs/" + run, token="agent", status=404)
    get(client, "tasks/" + task, token="agent", status=404)
    info = get(client, "tasks/" + task)
    assert info["status"] == "completed", info
    assert get(client, "runs/" + run) == info
    assert info["remaining"] == [] and len(info["outputs"]) == 1
    assert "evaluation" not in info and "result" not in info
    assert put(client, "tasks", body)["runRef"] == run
    assert (
        put(client, "tasks", body | {"expiresAt": expiry()}, status=409)["reason"]
        == "intent_conflict"
    )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.run").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM runtime.usage").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
    result = info["outputs"][0]["resultRef"]
    receipt = put(client, "deliveries", {"kind": "result", "resultRef": result})
    assert receipt["deliveryRef"]
    again = put(
        client,
        f"tasks/{task}/runs",
        {"expectedRun": run, "expiresAt": expiry()},
        status=202,
    )
    assert again["runRef"] != run and again["runNumber"] == 2
    assert get(client, "tasks/" + task)["outputs"][0]["resultRef"] != result
    assert get(client, "runs/" + run) == info
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM runtime.run_output").fetchone() == (2,)


@pytest.mark.parametrize("metered", [False, True])
def test_worker_recovery_after_claim_and_competing_continuations(
    client, db, monkeypatch, metered
):
    enable(client)
    if metered:
        budget = budgets.create_budget(
            client, kind="evaluation", maxConcurrency=None, amount="2"
        )
    request = WorkRequest.model_validate(budgets.CONTEXT | scheduled("one", "two"))
    manager = Operations(db)
    ticket, created = manager.register(g.ctx(), request, Ticket.model_validate)
    assert created
    task, run = ticket.taskRef, ticket.runRef
    # 受理和认领已提交，消息应答丢失。恢复时两位工作者竞争同一已证范围。
    with monkeypatch.context() as patch:
        patch.setattr(manager, "_execute", lambda *_: False)
        assert not manager.advance(g.ctx(), task, run)
    assert (
        get(client, "tasks", action="evaluate", workKey="request")["status"]
        == "running"
    )
    start = Barrier(2)

    def resume(_):
        start.wait(timeout=5)
        Operations(db).perform(task, run)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(resume, range(2)))
    state = get(client, f"runs/{run}")
    assert state["status"] == "completed"
    assert len(state["outputs"]) == len(state["attempts"]) == 2
    assert {out["port"] for out in state["outputs"]} == {"one", "two"}
    if metered:
        totals = budgets.balance(client, budget)
        assert totals["pending"] == "0" and totals["settled"] == "2"
    assert (
        put(client, f"tasks/{task}/attempts", {"runRef": str(run)}, status=409)[
            "reason"
        ]
        == "run_ended"
    )


def test_explicit_reference_repeat_has_its_own_single_expiry(client, db):
    enable(client)
    body = scheduled("fixed")
    take = body["evaluation"]["outputs"][0]
    take.update(mode="reference", expiresAt=body["expiresAt"])
    renewed = (datetime.now(UTC) + timedelta(minutes=40)).isoformat()
    blocked = put(client, "tasks", body | {"expiresAt": renewed}, status=422)
    assert blocked["reason"] == "invalid_work_output"
    first = submit(client, body)
    second = put(
        client,
        f"tasks/{first['taskRef']}/runs",
        {"expectedRun": first["runRef"], "expiresAt": renewed},
        status=202,
    )
    for run, requested in [(first, body["expiresAt"]), (second, renewed)]:
        detail = get(client, "runs/" + run["runRef"])
        (output,) = detail["outputs"]
        assert datetime.fromisoformat(output["expiresAt"]) == datetime.fromisoformat(
            requested
        )
        with db.transaction() as tx:
            specification, expires = tx.execute(
                "SELECT specification,expires_at FROM runtime.run WHERE id=%s",
                (run["runRef"],),
            ).fetchone()
        assert (
            evaluations.Evaluation.model_validate(specification).outputs[0].expires_at
            == expires
        )


def test_budget_defers_remaining_ports_then_cancel_retains_finished_part(client, db):
    enable(client)
    account = budgets.create_budget(
        client, amount="1", kind="evaluation", maxConcurrency=None
    )
    ticket = submit(client, scheduled("first", "second"))
    run, task = ticket["runRef"], ticket["taskRef"]
    state = get(client, "runs/" + run)
    assert state["status"] == "deferred" and state["remaining"] == ["second"]
    assert state["attempts"][0]["actual"] == "1"
    cancel = put(
        client, f"tasks/{task}/cancellations", {"runRef": run, "basis": "user stopped"}
    )
    assert cancel["requestedAt"] and cancel["stopped"]
    final = get(client, "tasks/" + task)
    assert final["status"] == "cancelled" and final["outputs"] == state["outputs"]
    assert budgets.balance(client, account)["settled"] == "1"
    assert (
        put(client, f"tasks/{task}/attempts", {"runRef": run}, status=409)["reason"]
        == "run_ended"
    )


def test_failed_port_rolls_back_adoption_but_counts_the_attempt(
    client, db, monkeypatch
):
    enable(client)
    account = budgets.create_budget(
        client, amount="2", kind="evaluation", maxConcurrency=None
    )
    original = evaluations.retain_in

    def interrupt(*args, **kwargs):
        ref = original(*args, **kwargs)
        if kwargs["port"] == "second":
            raise CalculationError("incomplete_input")
        return ref

    monkeypatch.setattr(evaluations, "retain_in", interrupt)
    result = submit(client, scheduled("first", "second"))
    snapshot = get(client, "runs/" + result["runRef"])
    assert snapshot["status"] == "failed" and snapshot["reason"] == "incomplete_input"
    assert snapshot["remaining"] == ["second"]
    assert budgets.balance(client, account)["settled"] == "2"
    with db.transaction() as tx:
        assert tx.execute("SELECT ref FROM computation.result").fetchall() == [
            (UUID(snapshot["outputs"][0]["resultRef"]),)
        ]


def test_queued_work_rechecks_delegation_and_approval_before_running(client, db):
    grant = enable(client)
    request = WorkRequest.model_validate(budgets.CONTEXT | scheduled("value"))
    ticket, _ = Operations(db).register(g.ctx(), request, Ticket.model_validate)
    g.change(client, grant, {"actions": ["inspect_work"]})
    Operations(db).perform(ticket.taskRef, ticket.runRef)
    status = get(client, f"tasks/{ticket.taskRef}")
    assert status["status"] == "failed" and status["reason"] == "authority_changed"
    assert not status["attempts"] and not status["outputs"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (0,)


def test_cancel_after_claim_releases_the_unspent_reservation(client, db, monkeypatch):
    enable(client)
    account = budgets.create_budget(
        client, amount="1", kind="evaluation", maxConcurrency=None
    )
    manager = Operations(db)
    request = WorkRequest.model_validate(budgets.CONTEXT | scheduled("first"))
    ticket, _ = manager.register(g.ctx(), request, Ticket.model_validate)
    task, run = ticket.taskRef, ticket.runRef
    with monkeypatch.context() as patch:
        patch.setattr(manager, "_execute", lambda *_: False)
        assert not manager.advance(g.ctx(), task, run)
    assert budgets.balance(client, account)["pending"] == "1"
    stopped = put(
        client,
        f"tasks/{task}/cancellations",
        {"runRef": str(run), "basis": "withdrawn"},
    )
    manager.perform(task, run)
    state = get(client, f"runs/{run}")
    assert stopped["stopped"] and state["status"] == "cancelled"
    assert state["attempts"][0]["actual"] == "0" and not state["outputs"]
    assert budgets.balance(client, account)["available"] == "1"


def test_cancel_during_an_active_port_preserves_exactly_its_result(
    client, db, monkeypatch
):
    enable(client)
    request = WorkRequest.model_validate(budgets.CONTEXT | scheduled("first", "second"))
    manager = Operations(db)
    ticket, _ = manager.register(g.ctx(), request, Ticket.model_validate)
    task, run = ticket.taskRef, ticket.runRef
    original = evaluations.retain_in
    written, finish = Event(), Event()

    def wait_for_cancel(*args, **kwargs):
        ref = original(*args, **kwargs)
        written.set()
        assert finish.wait(timeout=10)
        return ref

    monkeypatch.setattr(evaluations, "retain_in", wait_for_cancel)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(manager.perform, task, run)
        try:
            assert written.wait(timeout=10)
            receipt = put(
                client,
                f"tasks/{task}/cancellations",
                {"runRef": str(run), "basis": "stop requested"},
            )
            assert receipt["requestedAt"] and not receipt["stopped"]
        finally:
            finish.set()
        worker.result()
    state = get(client, f"runs/{run}")
    assert state["status"] == "cancelled" and state["remaining"] == ["second"]
    assert state["requestedAt"] == receipt["requestedAt"]
    assert [item["port"] for item in state["outputs"]] == ["first"]


def test_increased_budget_resumes_same_run_and_skips_completed_work(client, db):
    enable(client)
    account = budgets.create_budget(
        client, amount="1", kind="evaluation", maxConcurrency=None
    )
    ticket = submit(client, scheduled("first", "second"))
    task, run = ticket["taskRef"], ticket["runRef"]
    path = "runs/" + run
    initial = get(client, path)
    assert initial["status"] == "deferred"
    assert initial["reason"] == "budget_exhausted"
    put(
        client,
        f"budgets/{account}/changes",
        {"expectedRevision": 1, "ceiling": "2", "basis": "approved"},
    )
    resumed = put(client, f"tasks/{task}/attempts", {"runRef": run}, status=202)
    assert resumed["runRef"] == run
    final = get(client, path)
    assert final["status"] == "completed"
    assert final["outputs"][:1] == initial["outputs"] and len(final["attempts"]) == 2
    assert budgets.balance(client, account)["settled"] == "2"


def test_bad_expiry_leaves_key_free_and_closure_preserves_confirmed_work(client, db):
    enable(client)
    body = scheduled("first", "other")
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    assert (
        put(client, "tasks", body | {"expiresAt": past}, status=409)["reason"]
        == "deadline_elapsed"
    )
    put(client, "tasks", body | {"deadline": future}, status=422)
    get(client, "tasks", action="evaluate", workKey="request", status=404)
    ticket = submit(client, body)
    path = "runs/" + ticket["runRef"]
    detail = get(client, path)
    ref = detail["outputs"][0]["resultRef"]
    other = detail["outputs"][1]["resultRef"]
    assert not any(output.get("unavailableReason") for output in detail["outputs"])
    assert ref and detail["status"] == "completed"
    assert (
        put(client, f"results/{ref}/closures", {"basis": "finished"})["state"]
        == "closed"
    )
    with db.transaction() as tx:
        tx.execute(
            "UPDATE computation.result SET expires_at=clock_timestamp() WHERE ref=%s",
            (other,),
        )
    after = get(client, path)
    assert after["status"] == "completed" and after["remaining"] == []
    assert after["outputs"][0]["unavailableReason"] == "closed"
    assert after["outputs"][1]["unavailableReason"] == "expired"
    assert not after["outputs"][1].get("resultRef")
    assert not after["outputs"][0]["available"] and not after["outputs"][0].get(
        "resultRef"
    )
    put(client, "deliveries", {"kind": "result", "resultRef": ref}, status=409)
    put(client, "deliveries", {"kind": "result", "resultRef": other}, status=409)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM runtime.run_output").fetchone() == (2,)


def test_task_location_round_trips_mounted_unicode_and_reserved_characters(client, db):
    from urllib.parse import quote

    from .test_postgres import mounted
    from .test_service import AUTH, USE, service_app

    enable(client)
    prefix = "/应用/工作区 100%"
    uri = quote(prefix) + "/api/v1/tasks"
    with g.TestClient(mounted(service_app(db.settings), prefix)) as api:
        command = USE | scheduled("x")
        created = api.post(uri, headers=AUTH, json=command)
        assert created.status_code == 202, created.text
        link = created.headers["Location"]
        assert link == uri + "/" + created.json()["taskRef"]
        spec = api.get(quote(prefix) + "/openapi.json").json()
        contract = spec["paths"]["/api/v1/tasks"]["post"]["responses"]
        assert all("Location" in contract[code]["headers"] for code in ("200", "202"))
        status = api.get(link, headers=AUTH, params=USE)
        assert status.status_code == 200 and status.json()["status"] == "completed"
        known = api.post(uri, headers=AUTH, json=command)
        assert known.status_code == 200 and known.headers["Location"] == link


def test_read_single_port_when_progress_exceeds_limit(db, monkeypatch):
    from .test_service import service_app

    settings = db.settings.model_copy(update={"max_response_bytes": 1024})
    with g.TestClient(service_app(settings)) as api:
        grant = enable(api)
        issued = submit(api, scheduled("a", "b", "c"))
        task = "tasks/" + issued["taskRef"]
        run = "runs/" + issued["runRef"]
        assert get(api, task, status=422)["reason"] == "response_limit"
        get(api, run, port="unknown", status=404)
        checked = []
        check = evaluations.check_retained

        def inspect(tx, db, ctx, ref):
            checked.append(str(ref))
            return check(tx, db, ctx, ref)

        monkeypatch.setattr(evaluations, "check_retained", inspect)
        status = get(api, task, port="b")
        assert (
            not status["remaining"]
            and status["status"] == "completed"
            and "attempts" not in status
        )
        (item,) = status["outputs"]
        assert item["port"] == "b" and item["available"]
        assert checked == [item["resultRef"]]
        assert get(api, run, port="b") == status
        with db.transaction() as tx:
            assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
        g.change(api, grant, {"actions": ["inspect_work"]})
        (withheld,) = get(api, run, port="b")["outputs"]
        assert not withheld["available"] and not withheld.get("resultRef")
