"""默认应用重建连接池后只接入身份核验，按原委托续作和查证。"""

import pytest
from fastapi.testclient import TestClient

from suliu.api import create_app

from . import test_feedback as f
from . import test_feedback_exchange as exchange
from . import test_governance as g
from . import test_runtime as tasks
from . import test_runtime_budget as budgets
from .test_service import get, service_app

base_db = exchange.base_db
db = exchange.db


def restarted(db):
    return TestClient(create_app(db.settings, authenticate=g.identify))


def test_default_app_declares_operations_but_rejects_unverified_identity(db):
    with TestClient(create_app(db.settings)) as api:
        paths = api.get("/openapi.json").json()["paths"]
        published = {
            method["operationId"]
            for route in paths.values()
            for method in route.values()
        }
        assert {
            "registerWork",
            "resumeWork",
            "inspectRun",
            "inspectBudget",
            "findUsage",
            "settleUsage",
            "inspectMaterial",
            "subscribe",
            "pullSubscription",
            "inspectNotification",
            "reviewChange",
        } <= published
        assert "/api/v1/grants" not in paths
        assert get(api, "capabilities", status=401)["reason"] == "unauthenticated"
        f.put(api, "tasks", tasks.scheduled("left"), status=401)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.task").fetchone() == (0,)


def test_restart_resumes_only_unfinished_port_preserving_old_delivery_and_cost(db):
    with TestClient(service_app(db.settings)) as bootstrap:
        g.setup_source(bootstrap)
        source = f.proof_source(bootstrap)
        g.grant(
            bootstrap,
            "domain",
            None,
            {"actions": [*tasks.RIGHTS, "review_feedback", "submit_feedback"]},
        )
        account = budgets.create_budget(
            bootstrap, kind="evaluation", maxConcurrency=None, amount="1"
        )
        request = tasks.scheduled("left", "right")
        ticket = tasks.submit(bootstrap, request)
        run = "runs/" + ticket["runRef"]
        before = get(bootstrap, run)
        assert before["status"] == "deferred" and before["remaining"] == ["right"]
        first = before["outputs"][0]["resultRef"]
        claim = {"kind": "result", "resultRef": first}
        delivery = f.put(bootstrap, "deliveries", claim)["deliveryRef"]
        item = "deliveries/" + delivery
        bound = f.put(
            bootstrap, item + "/feedback", {"terms": f.terms(source, "L1")}, status=201
        )
        (receipt,), _ = f.stage(
            bootstrap,
            source,
            [f.observation(bound, observedAt=get(bootstrap, item)["confirmedAt"])],
        )
    with restarted(db) as api:
        assert "/api/v1/grants" not in api.get("/openapi.json").json()["paths"]
        assert f.put(api, "tasks", request)["runRef"] == ticket["runRef"]
        assert get(api, run) == before
        assert get(api, "materials/" + receipt)["status"] == "pending"
        f.put(
            api,
            f"budgets/{account}/changes",
            {"expectedRevision": 1, "ceiling": "2", "basis": "new period allowance"},
        )
        f.put(
            api,
            f"tasks/{ticket['taskRef']}/attempts",
            {"runRef": ticket["runRef"]},
            status=202,
        )
        completed = get(api, run)
        assert completed["status"] == "completed" and len(completed["attempts"]) == 2
        assert completed["outputs"][:1] == before["outputs"]
        f.verify(api, receipt)
        f.put(api, f"results/{first}/closures", {"basis": "ended"})
    with restarted(db) as api:
        latest = get(api, run)
        assert latest["status"] == "completed" and latest["runNumber"] == 1
        assert latest["outputs"][0]["unavailableReason"] == "closed"
        assert latest["outputs"][1] == completed["outputs"][1]
        assert get(api, "materials/" + receipt)["status"] == "verified"
        assert get(api, item)["feedback"]["verified"] == ["L0", "L1"]
        f.put(api, "deliveries", claim, status=409)
        f.put(
            api,
            f"tasks/{ticket['taskRef']}/attempts",
            {"runRef": ticket["runRef"]},
            status=409,
        )
        assert budgets.balance(api, account)["settled"] == "2"
        for attempt in latest["attempts"]:
            assert (
                get(api, "usage/" + attempt["attemptRef"])["units"][0]["actual"] == "1"
            )
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT (SELECT count(*) FROM runtime.run),
                      (SELECT count(*) FROM runtime.run_output),
                      (SELECT count(*) FROM service.delivery),
                      (SELECT count(*) FROM service.receipt)"""
        ).fetchone() == (1, 2, 1, 1)


def test_restart_preserves_confirmed_position_and_refuses_replay_after_withdrawal(db):
    with TestClient(service_app(db.settings)) as bootstrap:
        _, target, _, _, first, source, path = exchange.prepare(bootstrap, db)
        batch = exchange.snapshot(bootstrap, path, first["selection"])
        material = exchange.proof(bootstrap, source, batch)
    with restarted(db) as api:
        state = get(api, path, token="owner")["partitions"][0]
        assert state["nextRead"] == 1 and state["nextReceipt"] == 0
        exchange.call(api, path + "/receipts", materialRef=material, basis="checked")
        assert get(api, path, token="owner")["partitions"][0]["nextReceipt"] == 1
    with TestClient(service_app(db.settings)) as authority:
        g.change(authority, exchange.target_grant(db, target), None)
    with restarted(db) as api:
        exchange.snapshot(api, path, first["selection"], status=404)
        exchange.pull(api, path, 1, status=404)
        get(api, "materials/" + material, token="owner", status=404)
        ended = exchange.call(
            api, path + "/changes", generation=1, action="end", basis="stopped"
        )
        assert ended["status"] == "ended" and ended["partitions"] == []
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.exchange_progress"
        ).fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.receipt").fetchone() == (1,)


def _stop_after_evaluation(settings, task, run):
    import os

    from suliu import evaluations
    from suliu.database import Database

    retain = evaluations.retain_in

    def stop(*args, **kwargs):
        retain(*args, **kwargs)
        # 进程在计算后、提交前消失。主库只能确认没有提交结果。
        os._exit(46)

    evaluations.retain_in = stop
    tasks.Operations(Database(settings)).perform(task, run)


@pytest.mark.parametrize("action", ["cancel", "resume", "revoke"])
def test_crash_after_execution_keeps_unsettled_cost(db, action):
    from multiprocessing import get_context

    from suliu.runtime import work

    with TestClient(service_app(db.settings)) as client:
        role = tasks.enable(client)
        budget = budgets.create_budget(
            client, amount="1", kind="evaluation", maxConcurrency=None
        )
        request = tasks.WorkRequest.model_validate(
            budgets.CONTEXT | tasks.scheduled("value")
        )
        accepted, _ = tasks.Operations(db).register(
            g.ctx(), request, tasks.Ticket.model_validate
        )
        task, run = accepted.taskRef, accepted.runRef
        if action == "revoke":
            # 两个执行者取得同一认领。后到者不能用自己的准备失败覆盖先行者的费用。
            with db.transaction() as tx:
                waiting = work.claim(tx, g.ctx(), task, run)
        worker = get_context("spawn").Process(
            target=_stop_after_evaluation, args=(db.settings, task, run)
        )
        worker.start()
        worker.join(timeout=45)
        assert worker.exitcode == 46
        assert budgets.balance(client, budget)["pending"] == "1"
        if action == "cancel":
            result = f.put(
                client,
                f"tasks/{task}/cancellations",
                {"runRef": str(run), "basis": "stop after disconnect"},
            )
            assert result["stopped"]
        elif action == "revoke":
            g.change(client, role, {"actions": ["inspect_work", "manage_budget"]})
            manager = tasks.Operations(db)
            assert manager._execute(g.ctx(), waiting)
            manager.perform(task, run)
        else:
            resume = f"tasks/{task}/attempts"
            f.put(client, resume, {"runRef": str(run)}, status=202)
            deferred = get(client, f"runs/{run}")
            assert deferred["status"] == "deferred" and not deferred["outputs"]
            assert deferred["attempts"][0]["outcome"] == "interrupted"
            assert budgets.balance(client, budget)["available"] == "0"
            f.put(
                client,
                f"budgets/{budget}/changes",
                {
                    "expectedRevision": 1,
                    "ceiling": "2",
                    "basis": "additional allowance",
                },
            )
            f.put(client, resume, {"runRef": str(run)}, status=202)
        status = get(client, f"runs/{run}")
        if action == "resume":
            assert status["status"] == "completed" and len(status["outputs"]) == 1
            attempt, retry = status["attempts"]
            assert retry["attemptRef"] != attempt["attemptRef"]
            assert retry["outcome"] == "produced" and retry["actual"] == "1"
        else:
            assert not status["outputs"]
            assert status["status"] == ("cancelled" if action == "cancel" else "failed")
            (attempt,) = status["attempts"]
        assert attempt["actual"] is None
        assert budgets.balance(client, budget)["pending"] == "1"
        history = f"tasks/{task}/runs"
        (item,) = get(client, history)["items"]
        assert item["attempts"] == len(status["attempts"])
        (usage,) = item["usage"]
        assert usage["unit"] == "evaluations" and usage["pending"] == 1
        assert usage["actual"] == ("1" if action == "resume" else "0")
        path = f"usage/{attempt['attemptRef']}"
        result = f.put(
            client,
            path + "/settlements",
            {"actual": {"evaluations": "1"}, "basis": "worker report"},
        )
        assert result["units"][0]["actual"] == "1"
        balances = budgets.balance(client, budget)
        assert balances["pending"] == "0"
        assert balances["settled"] == ("2" if action == "resume" else "1")
        (updated,) = get(client, history)["items"][0]["usage"]
        assert updated["pending"] == 0
        assert updated["actual"] == balances["settled"] == updated["reserved"]
        with db.transaction() as tx:
            assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (
                int(action == "resume"),
            )
