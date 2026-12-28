"""无需外部反馈的真实发布对照，评审不能自行发布、认领采用或提前结案。"""

from uuid import uuid4

from . import test_feedback as f
from . import test_feedback_exchange as exchange
from . import test_governance as g
from . import test_releases as releases
from . import test_runtime as work
from . import test_supply as s
from . import test_supply_stop as stop
from .test_service import get, query

base_db = s.base_db
db = s.db
client = g.client


def send(client, x):
    return query(client, s.request(client, x), token="owner")["deliveryRef"]


def prepare(client, db):
    binding, _, x, base, one, _ = s.setup(client, db)
    g.grant(
        client,
        "domain",
        None,
        {"actions": ["review_change", "subscribe"]},
        token="owner",
    )
    first = s.publish(client, x, one["content"])
    baseline = send(client, x)
    second = s.publish(client, x, one["content"], first["selection"])
    candidate = send(client, x)
    body = {
        "objective": "response_bytes",
        "ceiling": db.settings.max_response_bytes,
        "observationMs": 1,
        "basis": "same controlled input",
        "limitations": ["single transfer"],
        "baseline": [baseline],
        "candidate": [candidate],
    }
    return body, second, binding, x, base, one


def assessment(client, ref, action, status=200, **body):
    return f.put(
        client,
        f"changes/{ref}/reviews",
        {"action": action, "basis": "confirmed"} | body,
        token="owner",
        status=status,
    )


def test_snapshot_and_direct_supply_have_different_delivery_costs(client, db):
    body, _, _, x, _, _ = prepare(client, db)
    sub = f.put(
        client,
        "subscriptions",
        {"plan": exchange.plan(client, x), "endsAt": work.expiry(), "mode": "replace"},
        token="owner",
        status=201,
    )
    batch = exchange.snapshot(
        client, "subscriptions/" + sub["subscriptionRef"], sub["baselineRef"]
    )
    alternative = body | {"candidate": [batch["deliveryRef"]]}
    invalid = f.put(client, "changes", alternative, token="owner", status=409)
    assert invalid["reason"] == "trial_not_comparable"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.change_review").fetchone() == (
            0,
        )


def test_selection_observation_and_close_are_independent(client, db):
    body, selected, _, x, _, _ = prepare(client, db)
    proposal = f.put(client, "changes", body, status=201, token="owner")
    assert proposal["status"] == "reviewed" and proposal["finding"] == "unchanged"
    assert proposal["baseline"]["totalBytes"] == proposal["candidate"]["totalBytes"]
    ref = proposal["changeRef"]
    assessment(client, ref, "observe", 409, observations=body["candidate"])
    assessment(client, ref, "adopt", 409, selection=str(uuid4()))
    accepted = assessment(client, ref, "adopt", selection=selected["selection"])
    assert accepted["status"] == "observing"
    assert (
        assessment(client, ref, "observe", 409, observations=body["candidate"])[
            "reason"
        ]
        == "observation_incomplete"
    )
    fresh = send(client, x)
    closed = assessment(client, ref, "observe", observations=[fresh])
    assert closed["status"] == "closed" and closed["after"] == "unchanged"
    assert get(client, f"changes/{ref}", token="owner") == closed
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.selection").fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM service.receipt").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (3,)


def test_failed_trial_needs_observed_exit_and_different_inputs_cannot_compare(
    client, db
):
    body, selected, binding, x, base, one = prepare(client, db)
    missing = body | {"candidate": [str(uuid4())]}
    assert (
        f.put(client, "changes", missing, status=404, token="owner")["reason"]
        == "not_found"
    )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.change_sample").fetchone() == (
            0,
        )
        assert tx.execute("SELECT count(*) FROM runtime.change_review").fetchone() == (
            0,
        )
    proposal = f.put(
        client, "changes", body | {"ceiling": 1}, status=201, token="owner"
    )
    assert proposal["status"] == "exit_required"
    ref = proposal["changeRef"]
    assessment(client, ref, "adopt", 409, selection=selected["selection"])
    assessment(client, ref, "exit", 409, selection=selected["selection"])
    stop.stop(client, selected["manifest"]["release"], selected["selection"])
    closed = assessment(client, ref, "exit", selection=selected["selection"])
    assert closed["status"] == "exited"
    other = releases.adopt(client, binding, x, base, "xy", one["selection"])
    s.allow(client, other["source"], x)
    s.publish(client, x, other["content"])
    changed = send(client, x)
    failure = f.put(
        client, "changes", body | {"candidate": [changed]}, status=409, token="owner"
    )
    assert failure["reason"] == "trial_not_comparable"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.change_review").fetchone() == (
            1,
        )


def test_exit_proves_the_actual_reselection_and_hides_samples_after_revocation(
    client, db
):
    body, selected, _, target, _, _ = prepare(client, db)
    proposal = f.put(client, "changes", body, status=201, token="owner")
    ref = proposal["changeRef"]
    release = selected["manifest"]["release"]
    first = selected["selection"]
    stop.stop(client, release, first)
    chosen = releases.choose(client, release)["selection"]
    assert chosen != first
    accepted = assessment(client, ref, "adopt", selection=chosen)
    assert accepted["status"] == "observing"
    stop.stop(client, release, chosen)
    invalid = assessment(client, ref, "exit", 409, selection=first)
    assert invalid["reason"] == "choice_unproven"
    closed = assessment(client, ref, "exit", selection=chosen)
    assert closed["status"] == "exited"
    assert [d["selection"] for d in closed["decisions"]] == [chosen, chosen]
    g.change(client, exchange.target_grant(db, target), None)
    get(client, f"changes/{ref}", token="owner", status=404)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM runtime.change_decision"
        ).fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (2,)
