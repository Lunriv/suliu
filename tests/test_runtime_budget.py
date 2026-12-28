"""用同一次 PostgreSQL 预留验证多范围、部分结算与竞争。"""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from time import monotonic
from uuid import uuid4

import pytest

from suliu.operations import BudgetError, reserve, settle

from . import test_governance as g
from .permissions import grant, post
from .test_service import get

client = g.client
db = g.db
ctx = g.ctx


CONTEXT = {"domain": "A", "purpose": "use", "scope": ["batch"]}


def create_budget(client, unit="evaluations", amount="10", **options):
    now = datetime.now(UTC)
    body = {
        "unit": unit,
        "kind": "exploration",
        "startsAt": (now - timedelta(hours=1)).isoformat(),
        "endsAt": (now + timedelta(hours=1)).isoformat(),
        "ceiling": amount,
        "basis": "approved",
        "maxConcurrency": 10,
    } | options
    return post(client, "budgets", CONTEXT | body, token="user", status=201)[
        "budgetRef"
    ]


def balance(client, ref, token="user", status=200):
    response = client.get(
        f"/api/v1/budgets/{ref}",
        params=CONTEXT,
        headers={"Authorization": "Bearer " + token},
    )
    assert response.status_code == status, response.text
    return response.json()


def test_layers_unsettled_cost_and_lowered_ceiling(client, db):
    grant(client, "domain", None, {"actions": ["manage_budget"]})
    domain = create_budget(client)
    subject = create_budget(client, amount="7", subject="user")
    rows = create_budget(client, "observations", "100")
    balance(client, domain, token="viewer", status=403)
    work = uuid4()
    costs = {"evaluations": Decimal(6), "observations": Decimal(99)}
    with db.transaction() as tx:
        reserve(tx, ctx(), work, costs)
        with pytest.raises(BudgetError, match="budget_exhausted"):
            reserve(tx, ctx(), uuid4(), {"evaluations": Decimal(2)})
        with pytest.raises(BudgetError, match="work_conflict"):
            reserve(tx, ctx(), work, {"evaluations": Decimal(1)})
        with pytest.raises(BudgetError, match="budget_missing"):
            reserve(tx, ctx(purpose="other"), uuid4(), costs)
        with pytest.raises(BudgetError, match="usage_conflict"):
            settle(tx, ctx("viewer"), work, {"evaluations": Decimal(0)}, "forged")
        with pytest.raises(BudgetError, match="usage_conflict"):
            settle(
                tx,
                replace(ctx(), scope=("other",)),
                work,
                {"evaluations": Decimal(0)},
                "wrong range",
            )
        settle(tx, ctx(), work, {"observations": Decimal(14)}, "observed")
        assert tx.execute("SELECT count(*) FROM runtime.usage").fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM runtime.charge").fetchone() == (3,)
    assert balance(client, domain)["available"] == "4"
    assert balance(client, rows)["settled"] == "14"
    assert balance(client, subject)["pending"] == "6"
    change = CONTEXT | {
        "expectedRevision": 1,
        "ceiling": "2",
        "basis": "adjusted",
        "maxConcurrency": 10,
    }
    path = f"budgets/{subject}/changes"
    adjusted = post(client, path, change, token="user")
    assert (adjusted["revision"], adjusted["available"]) == (2, "-4")
    assert (
        post(client, path, change, token="user", status=409)["reason"]
        == "budget_conflict"
    )
    with db.transaction() as tx:
        with pytest.raises(BudgetError, match="budget_exhausted"):
            reserve(tx, ctx(), uuid4(), {"evaluations": Decimal(1)})
        settle(tx, ctx(), work, {"evaluations": Decimal(1)}, "bill")
        settle(tx, ctx(), work, {"evaluations": Decimal(1)}, "bill")
        with pytest.raises(BudgetError, match="usage_conflict"):
            settle(tx, ctx(), work, {"evaluations": Decimal(0)}, "erase")
    assert balance(client, domain)["settled"] == "1"
    assert balance(client, subject)["available"] == "1"
    assert balance(client, subject)["pending"] == "0"


def test_two_workers_compete_for_last_unit(client, db):
    grant(client, "domain", None, {"actions": ["manage_budget"]})
    account = create_budget(client, amount="1")
    start = Barrier(2)

    def compete(_):
        with db.transaction() as tx:
            start.wait(timeout=5)
            try:
                reserve(tx, ctx(), uuid4(), {"evaluations": Decimal(1)})
            except BudgetError as error:
                return str(error)
            return "reserved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(compete, range(2))) == ["budget_exhausted", "reserved"]
    assert balance(client, account)["pending"] == "1"


def test_invalid_and_uncovered_costs_never_consume_credit(client, db):
    grant(client, "domain", None, {"actions": ["manage_budget"]})
    account = create_budget(client, amount="0.001")
    with db.transaction() as tx:
        for invalid in (
            {},
            {"evaluations": Decimal(-1)},
            {"evaluations": Decimal("NaN")},
            {"evaluations": Decimal("1e-16384")},
            {"evaluations": Decimal("1e131072")},
        ):
            with pytest.raises(BudgetError, match="invalid_usage"):
                reserve(tx, ctx(), uuid4(), invalid)
        with pytest.raises(BudgetError, match="budget_missing"):
            reserve(
                tx,
                ctx(),
                uuid4(),
                {"evaluations": Decimal("0.001"), "uncovered": Decimal(1)},
            )
        assert tx.execute("SELECT count(*) FROM runtime.meter").fetchone() == (0,)
    assert balance(client, account)["available"] == "0.001"


def test_unrepresentable_amounts_preserve_budget_and_original_reservation(client, db):
    grant(client, "domain", None, {"actions": ["manage_budget"]})
    ref = create_budget(client)
    work = uuid4()
    with db.transaction() as tx:
        reserve(tx, ctx(), work, {"evaluations": Decimal("0.1")})
    before = balance(client, ref)
    for extreme in ("1e-16384", "1e131072"):
        adjust = CONTEXT | {
            "expectedRevision": 1,
            "ceiling": extreme,
            "basis": "new",
            "maxConcurrency": 10,
        }
        rejected = post(
            client, f"budgets/{ref}/changes", adjust, token="user", status=422
        )
        assert rejected["reason"] == "invalid_usage"
        actual = CONTEXT | {"actual": {"evaluations": extreme}, "basis": "bill"}
        rejected = post(
            client, f"usage/{work}/settlements", actual, token="user", status=422
        )
        assert rejected["reason"] == "invalid_usage"
    assert balance(client, ref) == before
    assert get(client, f"usage/{work}")["units"][0]["actual"] is None


def test_missing_load_observation_defers_exploration_without_a_charge(client, db):
    grant(client, "domain", None, {"actions": ["manage_budget"]})
    ref = create_budget(client)
    with db.transaction() as tx:
        tx.execute("SET LOCAL track_activities=off")
        with pytest.raises(BudgetError, match="load_high"):
            reserve(tx, ctx(), uuid4(), {"evaluations": Decimal(1)})
        assert tx.execute("SELECT count(*) FROM runtime.meter").fetchone() == (0,)
    assert balance(client, ref)["pending"] == "0"


def test_active_database_work_pauses_only_new_exploration(client, db):
    grant(client, "domain", None, {"actions": ["manage_budget"]})
    ref = create_budget(client, maxConcurrency=1)
    pid = Future()
    amount = {"evaluations": Decimal(1)}

    def active_query():
        with db.transaction() as tx:
            pid.set_result(tx.execute("SELECT pg_backend_pid()").fetchone()[0])
            tx.execute("SELECT pg_advisory_xact_lock(53279)")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction() as tx:
            tx.execute("SELECT pg_advisory_xact_lock(53279)")
            busy = pool.submit(active_query)
            backend = pid.result(timeout=5)
            until = monotonic() + 3
            while not tx.execute("SELECT pg_blocking_pids(%s)", (backend,)).fetchone()[
                0
            ]:
                assert monotonic() < until
            with pytest.raises(BudgetError, match="load_high"):
                reserve(tx, ctx(), uuid4(), amount)
            assert tx.execute("SELECT count(*) FROM runtime.charge").fetchone() == (0,)
        busy.result()
    with db.transaction() as tx:
        work = uuid4()
        reserve(tx, ctx(), work, amount)
        settle(tx, ctx(), work, amount, "completed")
    assert balance(client, ref)["settled"] == "1"


def test_per_work_usage_exact_delegation_partial_settlement_and_unknown_balance(
    client, db
):
    grant(client, "domain", None, {"actions": ["manage_budget"]})
    grant(client, "domain", None, {"actions": ["manage_budget"]}, token="agent")
    account = create_budget(client, amount="5")
    observations = create_budget(client, "observations")
    owner = ctx()
    current, other = uuid4(), uuid4()
    with db.transaction() as tx:
        reserve(
            tx, owner, current, {"evaluations": Decimal(2), "observations": Decimal(5)}
        )
        reserve(tx, owner, other, {"evaluations": Decimal(1)})
    path = f"usage/{current}"

    def pay(amount, status=200, *, token="user", basis="verified bill"):
        return post(
            client,
            path + "/settlements",
            CONTEXT | {"actual": amount, "basis": basis},
            token=token,
            status=status,
        )

    operations = get(client, "capabilities", operation="manage_budget")["operations"]
    assert {binding["operationId"] for binding in operations[0]["bindings"]} >= {
        "findUsage",
        "inspectUsage",
        "settleUsage",
    }
    item = get(client, path)
    assert item["kind"] == "exploration" and item["requestRef"] == owner.request_ref
    assert all(u["actual"] is None and u["settledAt"] is None for u in item["units"])
    rows = get(client, "usage", requestRef=owner.request_ref)["items"]
    assert {row["workRef"] for row in rows} == {
        str(current),
        str(other),
    } and item in rows
    get(client, "usage", requestRef=owner.request_ref, token="agent", status=404)
    get(client, "usage", requestRef=uuid4().hex, status=404)
    get(client, path, token="agent", status=404)
    get(client, path, token="viewer", status=403)
    pay({"evaluations": 0}, token="agent", status=404)
    for invalid in [
        {},
        {"invalid": "-1"},
        {"evaluations": 0.1},
        {"observations": True},
    ]:
        pay(invalid, status=422)
    assert pay({"unknown": "0"}, status=409)["reason"] == "usage_conflict"
    with db.transaction() as tx:
        tx.execute("SELECT FROM runtime.meter WHERE work_id=%s FOR UPDATE", (current,))
        assert get(client, path) == item
        assert pay({"evaluations": "2"}, status=409)["reason"] == "work_in_progress"
    assert get(client, path) == item
    released = pay({"observations": 0})
    assert released == pay({"observations": "0"})
    assert released["units"][0]["actual"] is None
    assert released["units"][1]["actual"] == "0"
    assert balance(client, observations)["available"] == "10"
    assert balance(client, account)["pending"] == "3"
    pay({"evaluations": "0", "observations": 1}, status=409)
    pay({"observations": 0}, basis="different bill", status=409)
    assert get(client, path) == released
    settled = pay({"evaluations": "5"})
    assert settled["units"][0]["reserved"] == "2"
    assert settled["units"][0]["actual"] == "5"
    assert balance(client, account)["available"] == "-1"
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT u.unit,a.action,u.evidence FROM runtime.usage u
               JOIN governance.audit a ON a.id=u.decision_id WHERE u.work_id=%s ORDER BY u.unit""",
            (current,),
        ).fetchall() == [
            ("evaluations", "manage_budget", "verified bill"),
            ("observations", "manage_budget", "verified bill"),
        ]
        with pytest.raises(BudgetError, match="budget_exhausted"):
            reserve(tx, owner, uuid4(), {"evaluations": Decimal(1)})


def test_fractional_usage_reconciles_each_unit_exactly(client, db):
    grant(client, "domain", None, {"actions": ["manage_budget"]})
    time = create_budget(client, unit="cpu_seconds", amount="0.001")
    storage = create_budget(client, unit="byte_hours", amount="17.5")
    work = uuid4()
    with db.transaction() as tx:
        reserve(
            tx,
            ctx(),
            work,
            {"cpu_seconds": Decimal("0.00075"), "byte_hours": Decimal("7.5")},
        )
    path = f"usage/{work}/settlements"
    body = CONTEXT | {"actual": {"cpu_seconds": "0.000125"}, "basis": "verified time"}
    first = post(client, path, body, token="user")
    assert first == post(
        client, path, body | {"actual": {"cpu_seconds": "0.0001250"}}, token="user"
    )
    assert Decimal(balance(client, time)["available"]) == Decimal("0.000875")
    assert Decimal(balance(client, storage)["pending"]) == Decimal("7.5")
    post(
        client,
        path,
        CONTEXT | {"actual": {"byte_hours": "7.75"}, "basis": "storage bill"},
        token="user",
    )
    assert Decimal(balance(client, storage)["available"]) == Decimal("9.75")
    assert Decimal(balance(client, storage)["pending"]) == 0


def test_recovery_releases_claim_if_authority_was_lost_before_execution(client, db):
    from suliu.runtime import work

    from . import test_runtime as tasks

    role = tasks.enable(client)
    account = create_budget(client, kind="evaluation", maxConcurrency=None, amount="1")
    service = tasks.Operations(db)
    request = tasks.WorkRequest.model_validate(CONTEXT | tasks.scheduled("value"))
    owner = ctx()
    ticket, _ = service.register(owner, request, tasks.Ticket.model_validate)
    with db.transaction() as tx:
        claim = work.claim(tx, owner, ticket.taskRef, ticket.runRef)
    assert balance(client, account)["pending"] == "1"
    g.change(client, role, {"actions": ["inspect_work", "manage_budget"]})
    service.perform(ticket.taskRef, ticket.runRef)
    state = get(client, f"runs/{ticket.runRef}")
    assert state["status"] == "failed" and state["reason"] == "authority_changed"
    assert not state["outputs"] and state["attempts"][0]["actual"] == "0"
    assert get(client, f"usage/{claim.attempt}")["units"][0]["actual"] == "0"
    assert balance(client, account)["available"] == "1"
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT (SELECT count(*) FROM computation.result),
                      (SELECT count(*) FROM service.delivery)"""
        ).fetchone() == (0, 0)


def test_worker_owns_the_pending_attempt_until_it_finishes(client, db):
    from suliu.runtime import work

    from . import test_runtime as tasks

    tasks.enable(client)
    account = create_budget(client, kind="evaluation", maxConcurrency=None, amount="1")
    service = tasks.Operations(db)
    request = tasks.WorkRequest.model_validate(CONTEXT | tasks.scheduled("value"))
    owner = ctx()
    ticket, _ = service.register(owner, request, tasks.Ticket.model_validate)
    with db.transaction() as tx:
        claim = work.claim(tx, owner, ticket.taskRef, ticket.runRef)
    path = f"usage/{claim.attempt}"
    body = CONTEXT | {"actual": {"evaluations": 0}, "basis": "manual release"}
    pending = get(client, path)
    assert pending["kind"] == "evaluation" and pending["units"][0]["actual"] is None
    blocked = post(client, path + "/settlements", body, status=409, token="user")
    assert blocked["reason"] == "work_in_progress"
    assert balance(client, account)["pending"] == "1"
    service.perform(ticket.taskRef, ticket.runRef)
    usage = get(client, path)
    assert (
        usage["units"][0]["actual"] == "1" and usage["units"][0]["basis"] == "produced"
    )
    post(client, path + "/settlements", body, status=409, token="user")
    assert balance(client, account)["settled"] == "1"
