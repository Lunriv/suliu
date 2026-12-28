"""Dreaming 只对实际可区分的问题取证，M08 预留与结算均用真实数据库。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic
from uuid import uuid4

import psycopg

from suliu import operations
from suliu.sources import Sources

from . import test_analytics as analysis
from . import test_governance as g
from .test_retrieval import INT, TEXT, call, load, source
from .test_service import get

db = analysis.db
client = analysis.client
ACTIONS = [*analysis.OWNER, "explore", "manage_budget"]


def budget(client, unit, ceiling, concurrency=8):
    now = datetime.now(UTC)
    return call(
        client,
        "budgets",
        {
            "kind": "exploration",
            "unit": unit,
            "ceiling": str(ceiling),
            "subject": "user",
            "startsAt": (now - timedelta(hours=1)).isoformat(),
            "endsAt": (now + timedelta(hours=1)).isoformat(),
            "maxConcurrency": concurrency,
            "basis": "approved",
        },
        201,
    )["budgetRef"]


def explore(client, item, **options):
    return call(client, "explorations", {"inputs": [item], **options})


def forbid_read(*args, **kwargs):
    raise AssertionError("unadmitted exploration read data")


def test_empty_candidate_space_does_not_read_or_reserve(client, db, monkeypatch):
    binding = source(
        client, {"id": INT, "code": INT, "text": TEXT}, ACTIONS, key=[["id"]]
    )
    item, _ = load(client, binding, [{"id": 1, "code": 2, "text": "private"}])
    with monkeypatch.context() as patch:
        patch.setattr(Sources, "evaluate_fixed", forbid_read)
        response = explore(client, item)
    assert response["state"] == "stopped" and response["reason"] == "no_eligible_fields"
    assert response["result"] == [] and "deliveryRef" not in response
    with db.transaction() as tx:
        for table in ("runtime.meter", "analytics.exploration", "service.handoff"):
            assert tx.execute("SELECT count(*) FROM " + table).fetchone() == (0,)


def test_defer_before_read_reopen_meter_and_skip_rephrasing(client, db, monkeypatch):
    binding = analysis.numeric_source(client, actions=ACTIONS)
    item, _ = analysis.batch(client, binding, 1, [1, 2, 3])
    clone, _ = analysis.batch(client, binding, 1, [1, 2, 3])
    with monkeypatch.context() as patch:
        patch.setattr(Sources, "evaluate_fixed", forbid_read)
        missing = explore(client, item)
        assert missing["state"] == "deferred" and missing["reason"] == "budget_missing"
        assert missing["cost"] == {"observations": 0, "evaluations": 0}
        observations = budget(client, "observations", 1)
        evaluations = budget(client, "evaluations", 10)
        low = explore(client, item)
        assert low["reason"] == "budget_exhausted" and "deliveryRef" not in low
    call(
        client,
        f"budgets/{observations}/changes",
        {
            "expectedRevision": 1,
            "ceiling": "10",
            "maxConcurrency": 8,
            "basis": "capacity restored",
        },
    )
    opened = explore(client, item, maxCandidates=1)
    assert opened["state"] == "observed" and opened["cost"] == {
        "observations": 3,
        "evaluations": 1,
    }
    assert opened["result"][0]["check"] == "equal_centers"
    assert get(client, "deliveries/" + opened["deliveryRef"])["providedMembers"] == 1
    with monkeypatch.context() as patch:
        patch.setattr(Sources, "evaluate_fixed", forbid_read)
        same = explore(client, item, maxCandidates=2)
    assert same["reason"] == "no_new_evidence" and same["cost"]["observations"] == 0
    repeated = explore(client, clone)
    assert repeated["reason"] == "equivalent_material" and repeated["result"] == []
    assert get(client, "budgets/" + observations)["settled"] == "6"
    assert get(client, "budgets/" + evaluations)["settled"] == "2"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM analytics.finding").fetchone() == (0,)
        assert dict(
            tx.execute(
                "SELECT state,count(*) FROM analytics.exploration GROUP BY state"
            ).fetchall()
        ) == {
            "deferred": 2,
            "observed": 2,
        }


def test_unknown_usage_remains_pending_in_original_account(client, db, monkeypatch):
    binding = analysis.numeric_source(client, actions=ACTIONS)
    item, _ = analysis.batch(client, binding, 1, [3, 4])
    meter = budget(client, "observations", 5)
    budget(client, "evaluations", 3)
    work = uuid4()
    with db.transaction() as tx:
        operations.reserve(
            tx, g.ctx(), work, {"observations": Decimal(5), "evaluations": Decimal(1)}
        )
        operations.settle(
            tx, g.ctx(), work, {"evaluations": Decimal(1)}, "observation count pending"
        )
    with monkeypatch.context() as patch:
        patch.setattr(Sources, "evaluate_fixed", forbid_read)
        assert explore(client, item)["reason"] == "budget_exhausted"
    assert get(client, "budgets/" + meter)["pending"] == "5"
    with db.transaction() as tx:
        operations.settle(
            tx, g.ctx(), work, {"observations": Decimal(1)}, "meter received"
        )
    assert explore(client, item)["state"] == "observed"
    assert get(client, "budgets/" + meter)["settled"] == "3"


def test_concurrent_same_exploration_uses_one_work_unit(client, db):
    binding = analysis.numeric_source(client, actions=ACTIONS)
    item, _ = analysis.batch(client, binding, 1, [3, 4])
    rows = budget(client, "observations", 2)
    jobs = budget(client, "evaluations", 1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: explore(client, item), range(2)))
    assert sorted(r["state"] for r in replies) == ["observed", "stopped"]
    assert sum(r["cost"]["observations"] for r in replies) == 2
    assert get(client, "budgets/" + rows)["settled"] == "2"
    assert get(client, "budgets/" + jobs)["settled"] == "1"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM analytics.exploration").fetchone() == (
            1,
        )
        assert tx.execute("SELECT count(*) FROM runtime.meter").fetchone() == (1,)


def test_equivalent_observations_do_not_reopen_after_reordering_or_reformatting(client):
    binding = analysis.numeric_source(
        client,
        actions=ACTIONS,
        fields={"time": analysis.TIME, "category": analysis.GROUP},
    )
    original = [
        {"id": 1, "x": "10", "category": "a", "time": "2026-01-01T00:00:00Z"},
        {"id": 2, "x": "20", "category": "b", "time": "2026-01-02T00:00:00Z"},
    ]
    formatted = [
        {"id": 2, "x": "20.00", "category": "b", "time": "2026-01-02T08:00:00+08:00"},
        {"id": 1, "x": "10.0", "category": "a", "time": "2026-01-01T08:00:00+08:00"},
    ]
    changed = [formatted[0] | {"category": "a"}, formatted[1] | {"category": "b"}]
    units = [load(client, binding, rows)[0] for rows in (original, formatted, changed)]
    observations = budget(client, "observations", 10)
    budget(client, "evaluations", 4)
    assert explore(client, units[0])["state"] == "observed"
    clone = explore(client, units[1])
    assert clone["state"] == "stopped" and clone["reason"] == "equivalent_material"
    assert clone["cost"] == {"observations": 2, "evaluations": 1}
    assert explore(client, units[2])["state"] == "observed"
    assert get(client, "budgets/" + observations)["settled"] == "6"


def test_online_pressure_pauses_a_new_scan(client, db, monkeypatch):
    binding = analysis.numeric_source(client, actions=ACTIONS)
    item, _ = analysis.batch(client, binding, 1, [1, 2, 3])
    budget(client, "observations", 10, concurrency=1)
    budget(client, "evaluations", 2, concurrency=1)
    dsn = db.settings.database_url.get_secret_value()
    with (
        psycopg.connect(dsn, autocommit=True) as waiting,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        with db.transaction() as locked:
            locked.execute("SELECT pg_advisory_xact_lock(54832)")
            future = executor.submit(
                waiting.execute, "SELECT pg_advisory_xact_lock(54832)"
            )
            deadline = monotonic() + 4
            while monotonic() < deadline:
                if locked.execute(
                    "SELECT cardinality(pg_blocking_pids(%s))",
                    (waiting.info.backend_pid,),
                ).fetchone()[0]:
                    break
            else:
                raise AssertionError(
                    "the concurrent PostgreSQL query never became active"
                )
            with monkeypatch.context() as patch:
                patch.setattr(Sources, "evaluate_fixed", forbid_read)
                paused = explore(client, item)
            assert (
                paused["reason"] == "load_high"
                and paused["reopen"] == "capacity_available"
            )
        future.result(timeout=5)
    assert explore(client, item)["state"] == "observed"


def test_confirm_with_precommitted_window_then_reopen_on_counter(client, db):
    binding = analysis.numeric_source(client, actions=ACTIONS)
    initial, _ = analysis.batch(client, binding, 1, [1, 2, 2, 10, 11])
    check, _ = analysis.batch(client, binding, 6, [3, 4, 5])
    counter, _ = analysis.batch(client, binding, 9, [0, 1, 2])
    budget(client, "observations", 40)
    budget(client, "evaluations", 10)
    confirmed = explore(client, initial, confirmation=check)
    assert confirmed["reason"] == "independent_check_complete"
    assert confirmed["result"][0]["withoutExtreme"] == "3.75"
    assert confirmed["cost"] == {"observations": 8, "evaluations": 2}
    assessment = confirmed["validation"]
    assert (
        assessment["verdict"] == "supported" and assessment["independentWindows"] == 1
    )
    assert assessment["criterion"]["threshold"] == "2"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM analytics.finding").fetchone() == (0,)
        charged = dict(
            tx.execute(
                "SELECT unit,actual FROM runtime.usage WHERE work_id=%s",
                (confirmed["workRef"],),
            ).fetchall()
        )
        assert charged == confirmed["cost"]
    issued = analysis.issue(client, [analysis.member(assessment)])
    assert analysis.finding(client, issued)["status"] == "active"
    again = explore(client, check, claimRef=assessment["claimRef"])
    assert again["reason"] == "no_new_evidence"
    reviewed = explore(client, counter, claimRef=assessment["claimRef"])
    assert reviewed["reason"] == "new_counterevidence"
    assert reviewed["validation"]["verdict"] == "refuted"
    assert reviewed["validation"]["claimRef"] == assessment["claimRef"]
    assert analysis.finding(client, issued)["status"] == "review_required"
    assert (
        explore(client, counter, claimRef=assessment["claimRef"])["reason"]
        == "no_new_evidence"
    )


def test_reserved_confirmation_released_if_counterexample_suffices(client):
    binding = analysis.numeric_source(client, actions=ACTIONS)
    initial, _ = analysis.batch(client, binding, 1, [1, 2, 3, 4, 100])
    check, _ = analysis.batch(client, binding, 6, [3, 4])
    observations = budget(client, "observations", 7)
    evaluations = budget(client, "evaluations", 2)
    response = explore(client, initial, confirmation=check)
    assert response["result"][0]["check"] == "direction_not_robust"
    assert (
        "validation" not in response
        and "no_testable_direction" in response["limitations"]
    )
    assert response["cost"] == {"observations": 5, "evaluations": 1}
    assert get(client, "budgets/" + observations)["available"] == "2"
    assert get(client, "budgets/" + evaluations)["available"] == "1"


def test_total_unchanged_but_opposite_contributions_survive_shared_scan(client):
    binding = analysis.numeric_source(
        client, actions=ACTIONS, fields={"category": analysis.GROUP}
    )

    def group(a, b):
        return load(
            client,
            binding,
            [
                {"id": 1, "category": "a", "x": a},
                {"id": 2, "category": "b", "x": b},
            ],
        )[0]

    reference, active = group("10", "20"), group("15", "15")
    budget(client, "observations", 4)
    budget(client, "evaluations", 2)
    response = explore(client, active, reference=reference)
    assert response["cost"] == {"observations": 4, "evaluations": 2}
    offset = response["result"][0]
    assert offset["kind"] == "offsetting_contributions"
    assert [offset[k] for k in ("change", "positive", "negative", "residual")] == [
        "0",
        "5",
        "-5",
        "0",
    ]
    assert "no_causal_inference" in response["limitations"]


def test_minimum_support_applies_to_both_windows_and_all_feature_types(client):
    binding = analysis.numeric_source(
        client,
        actions=ACTIONS,
        fields={
            "category": analysis.GROUP | {"required": False, "nullable": True},
            "time": analysis.TIME,
        },
    )
    reference, _ = load(
        client,
        binding,
        [
            {"id": 1, "x": "10", "category": "a", "time": "2026-01-01T00:00:00Z"},
            {"id": 2, "x": "20", "category": None},
        ],
    )
    current, _ = load(
        client,
        binding,
        [
            {"id": 1, "x": "20", "category": "a", "time": "2026-02-01T00:00:00Z"},
            {"id": 2, "x": "10", "category": "b", "time": "2026-02-02T00:00:00Z"},
        ],
    )
    budget(client, "observations", 8)
    budget(client, "evaluations", 4)
    result = explore(client, current, reference=reference, maxCandidates=5)
    by_path = {r["path"][0]: r for r in result["result"]}
    assert by_path["x"]["check"] == "equal_centers"
    assert not any(r["kind"] == "offsetting_contributions" for r in result["result"])
    for key in ("category", "time"):
        limited = by_path[key]
        assert (
            limited["kind"] == "coverage"
            and limited["reason"] == "insufficient_support"
        )
        assert limited["minimumSupport"] == limited["observed"] == 2
        assert limited["referenceCount"] == limited["referenceMissing"] == 1
    relaxed = explore(
        client, current, reference=reference, minimumSupport=1, maxCandidates=5
    )
    assert not any(r["kind"] == "offsetting_contributions" for r in relaxed["result"])
    category = next(r for r in relaxed["result"] if r["path"] == ["category"])
    assert (
        category["kind"] == "composition_change" and category["referenceMissing"] == 1
    )
