"""发现价值按实发版本、实际收件方和独立来件逐级核查。"""

from datetime import UTC, datetime

from suliu import storage

from . import test_analytics as a
from . import test_feedback as proof
from . import test_governance as g
from .test_analytics_exploration import forbid_read
from .test_retrieval import call
from .test_service import get

client = a.client
db = a.db


def value(client, issued, delivery=None, **options):
    return get(
        client,
        f"findings/{issued['findingRef']}/revisions/{issued['revision']}/value",
        **({"deliveryRef": delivery} if delivery else {}),
        **options,
    )


def adopt(client):
    binding = a.numeric_source(
        client, actions=[*a.OWNER, "submit_feedback", "review_feedback"]
    )
    item, grant = a.batch(client, binding, 1, [6, 8, 12])
    claim = a.analyze(client, item, criterion=a.RULE)
    return a.issue(client, [a.member(claim)]), claim, grant


def test_value_separates_adoption_delivery_use_and_outcome(client, db, monkeypatch):
    issued, _, _ = adopt(client)
    first = value(client, issued)
    assert first["adopted"] and first["status"] == "active"
    assert (
        first["delivered"]
        == first["received"]
        == first["used"]
        == first["outcome"]
        == "unknown"
    )
    assert "deliveryRef" not in first
    delivery = a.finding(client, issued)["deliveryRef"]
    with monkeypatch.context() as patch:
        patch.setattr(storage, "read_rows", forbid_read)
        sent = value(client, issued, delivery)
    assert sent["delivered"] == "verified"
    assert sent["received"] == sent["used"] == sent["outcome"] == "unknown"
    assert "no_verified_feedback" in sent["limitations"]
    source = proof.proof_source(client)
    terms = proof.put(
        client,
        f"deliveries/{delivery}/feedback",
        {"terms": proof.terms(source)},
        status=201,
    )
    assert terms["versions"] == [delivery]
    use = proof.observation(terms, "use")
    (received, used), right = proof.stage(
        client, source, [proof.observation(terms), use]
    )
    assert value(client, issued, delivery) == sent
    proof.verify(client, received)
    receipt = value(client, issued, delivery)
    assert receipt["received"] == "verified" and receipt["used"] == "unknown"
    proof.verify(client, used)
    assert value(client, issued, delivery)["used"] == "verified"
    window = proof.observation(
        terms,
        "outcome",
        result="negative",
        useRef=used,
        windowStart=use["observedAt"],
        windowEnd=datetime.now(UTC).isoformat(),
    )
    (outcome,), _ = proof.stage(client, source, [window])
    proof.verify(client, outcome)
    verified = value(client, issued, delivery)
    assert verified["outcome"] == "verified"
    assert "negative" not in str(verified)
    assert "no_causal_inference" in verified["limitations"]
    other = a.finding(client, issued)["deliveryRef"]
    assert value(client, issued, other)["outcome"] == "unknown"
    g.change(client, right, None)
    assert value(client, issued, delivery) == sent
    with db.transaction() as tx:
        assert (
            tx.execute(
                "SELECT count(*) FROM service.handoff WHERE query_basis->>'processing'='finding'"
            ).fetchone()[0]
            == 2
        )


def test_value_binds_claim_delivery_and_current_authority(client):
    issued, claim, right = adopt(client)
    value(client, issued, claim["deliveryRef"], status=404)
    sent = a.finding(client, issued)["deliveryRef"]
    withdrawn = call(
        client,
        f"findings/{issued['findingRef']}/revisions",
        {"decision": "withdraw", "previous": 1, "basis": "withdrawn"},
        201,
    )
    value(client, withdrawn, sent, status=404)
    history = value(client, issued, sent)
    assert history["adopted"] and history["status"] == "withdrawn"
    assert history["delivered"] == "verified" and history["outcome"] == "unknown"
    g.change(client, right, None)
    value(client, issued, sent, status=404)
