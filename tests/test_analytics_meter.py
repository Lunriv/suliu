"""U09 与 M08 共用工作号和预留。失败、缩权、人工核销与正在执行的取数互斥。"""

from fastapi.testclient import TestClient

from suliu import analytics_exploration
from suliu.api import create_app
from suliu.computation.plan import CalculationError
from suliu.sources import Sources

from . import test_analytics as analysis
from . import test_governance as g
from .test_analytics_exploration import ACTIONS, budget, explore, forbid_read
from .test_retrieval import access, call
from .test_service import get

db = analysis.db
client = analysis.client


def funded(client):
    binding = analysis.numeric_source(client, actions=ACTIONS)
    item, grant = analysis.batch(client, binding, 1, [3, 4])
    rows = budget(client, "observations", 6)
    runs = budget(client, "evaluations", 3)
    return item, grant, rows, runs


def usage(client, failure):
    (item,) = get(client, "usage", requestRef=failure["requestRef"])["items"]
    assert item["kind"] == "exploration" and item["requestRef"] == failure["requestRef"]
    assert get(client, "usage/" + item["workRef"]) == item
    return item["workRef"], {u["unit"]: u["actual"] for u in item["units"]}


def settle(client, work, unit, amount, status=200):
    return call(
        client,
        f"usage/{work}/settlements",
        {"actual": {unit: amount}, "basis": "verified observation log"},
        status,
    )


def test_failed_delivery_counts_completed_reads_and_can_retry(client, db):
    item, _, rows, runs = funded(client)
    settings = db.settings.model_copy(update={"max_response_bytes": 128})
    with TestClient(
        create_app(settings, authenticate=g.identify, grant_authority=g.authority)
    ) as limited:
        failed = call(limited, "explorations", {"inputs": [item]}, 422)
    assert failed["reason"] == "response_limit"
    work, cost = usage(client, failed)
    assert cost == {"evaluations": "1", "observations": "2"}
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
        assert tx.execute(
            "SELECT state FROM analytics.exploration WHERE work_id=%s", (work,)
        ).fetchone() == ("interrupted",)
    assert explore(client, item)["state"] == "observed"
    assert get(client, "budgets/" + rows)["settled"] == "4"
    assert get(client, "budgets/" + runs)["settled"] == "2"


def test_uncertain_usage_requires_all_units_before_reopening(client, db, monkeypatch):
    item, _, rows, runs = funded(client)

    def interrupted(*args, **kwargs):
        raise CalculationError("input_limit")

    with monkeypatch.context() as patch:
        patch.setattr(Sources, "evaluate_fixed", interrupted)
        failed = call(client, "explorations", {"inputs": [item]}, 422)
    assert failed["reason"] == "input_limit"
    work, cost = usage(client, failed)
    assert cost == {"evaluations": None, "observations": None}
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT state FROM analytics.exploration WHERE work_id=%s", (work,)
        ).fetchone() == ("uncertain",)
    with monkeypatch.context() as patch:
        patch.setattr(Sources, "evaluate_fixed", forbid_read)
        pending = explore(client, item)
        assert pending["state"] == "stopped" and pending["reason"] == "work_pending"
        assert pending["reopen"] == "usage_reconciled" and "deliveryRef" not in pending
        settle(client, work, "evaluations", "1")
        assert get(client, "budgets/" + rows)["pending"] == "2"
        assert get(client, "budgets/" + runs)["pending"] == "0"
        assert explore(client, item)["reason"] == "work_pending"
        settle(client, work, "observations", "1")
    next_run = explore(client, item)
    assert next_run["state"] == "observed" and next_run["workRef"] != work
    assert get(client, "budgets/" + rows)["settled"] == "3"
    assert get(client, "budgets/" + runs)["settled"] == "2"


def test_changed_slice_after_reservation_cannot_run(client, monkeypatch):
    item, grant, rows, _ = funded(client)
    original = analytics_exploration.explore_in

    def change(observations, body, ticket):
        g.change(client, grant, access([["id"], ["x"]]) | {"positions": [0]})
        return original(observations, body, ticket)

    with monkeypatch.context() as patch:
        patch.setattr(analytics_exploration, "explore_in", change)
        patch.setattr(Sources, "evaluate_fixed", forbid_read)
        failed = call(client, "explorations", {"inputs": [item]}, 409)
    assert failed["reason"] == "version_conflict"
    _, cost = usage(client, failed)
    assert cost == {"evaluations": "0", "observations": "0"}
    assert get(client, "budgets/" + rows)["available"] == "6"
    assert explore(client, item)["cost"]["observations"] == 1


def test_manual_settlement_in_gap_prevents_second_charge(client, monkeypatch):
    item, _, rows, runs = funded(client)
    original = analytics_exploration.explore_in

    def clarify(observations, body, ticket):
        settle(client, ticket.work, "evaluations", "1")
        return original(observations, body, ticket)

    with monkeypatch.context() as patch:
        patch.setattr(analytics_exploration, "explore_in", clarify)
        patch.setattr(Sources, "evaluate_fixed", forbid_read)
        failed = call(client, "explorations", {"inputs": [item]}, 409)
    assert failed["reason"] == "version_conflict"
    work, cost = usage(client, failed)
    assert cost == {"evaluations": "1", "observations": None}
    assert explore(client, item)["reason"] == "work_pending"
    settle(client, work, "observations", "0")
    assert explore(client, item)["state"] == "observed"
    assert get(client, "budgets/" + rows)["settled"] == "2"
    assert get(client, "budgets/" + runs)["settled"] == "2"


def test_running_read_prevents_manual_correction(client, monkeypatch):
    item, _, rows, runs = funded(client)
    original = Sources.evaluate_fixed

    def inspect(source, tx, *args, **kwargs):
        work = tx.execute(
            "SELECT work_id FROM analytics.exploration WHERE state='reserved'"
        ).fetchone()[0]
        assert (
            settle(client, work, "observations", "0", 409)["reason"]
            == "work_in_progress"
        )
        return original(source, tx, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Sources, "evaluate_fixed", inspect)
        assert explore(client, item)["state"] == "observed"
    assert get(client, "budgets/" + rows)["settled"] == "2"
    assert get(client, "budgets/" + runs)["settled"] == "1"
