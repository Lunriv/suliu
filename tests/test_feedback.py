"""U02 原件、U06 实发、U08 材料核实分别取得证据。"""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from suliu import feedback

from . import test_governance as g
from .test_registry import contract, draft, issue
from .test_service import get, known, permissions, query, service_app
from .test_sources import allow_submit, register, submit

client = g.client
db = g.db

_TEXT = {"type": "text"}
_FIELDS = {
    name: {"value": _TEXT, "required": False}
    for name in (
        "kind",
        "recipient",
        "deliveryRef",
        "observedAt",
        "basis",
        "start",
        "end",
        "windowStart",
        "windowEnd",
        "result",
        "useRef",
        "dataset",
        "previous",
        "correction",
    )
}
_FIELDS["versions"] = {"value": {"type": "array", "items": _TEXT}, "required": False}
_DESCRIPTOR = {
    "grain": "evidence",
    "ordered": True,
    "fields": {"proof": {"value": {"type": "object", "fields": _FIELDS}}},
}
_PATHS = [["proof", key] for key in _FIELDS]


def put(api, path, body, *, status=200, token="user", domain=g.A):
    return g.post(
        api,
        path,
        {"purpose": "use", "scope": ["batch"]} | body,
        domain,
        status=status,
        token=token,
    )


def proof_source(api, domain=g.A, *, result_type=None):
    def issue_body(body):
        resource = g.post(
            api, "definitions", body | {"shortKey": "feedback"}, domain, status=201
        )
        g.grant(
            api,
            "revision",
            resource["revision"],
            {"actions": ["issue", "bind"]},
            domain,
            purpose="register",
            token="owner",
        )
        issue(api, resource, domain)
        return resource

    descriptor = deepcopy(_DESCRIPTOR)
    if result_type is not None:
        descriptor["fields"]["proof"]["value"]["fields"]["result"]["value"] = (
            result_type
        )
    model = issue_body(draft(descriptor))
    signed = issue_body(contract(model["revision"]))
    binding = register(api, signed, domain, key="feedback")
    allow_submit(api, binding, domain)
    return binding


def terms(binding, level="L3"):
    return {
        "source": binding["source"],
        "binding": binding["bindingRevision"],
        "issuer": "owner",
        "path": ["proof"],
        "level": level,
        "basis": "verified contract",
    }


def prepare(api, *, result_type=None):
    ref = str(g.load_batch(api))
    grant = g.grant(api, "submission", ref, permissions())["grant"]
    body = known(ref, ("name",))
    issued = query(api, body)
    assert len(issued["result"]) == 2
    delivery = issued["deliveryRef"]
    source = proof_source(api, result_type=result_type)
    domain = g.grant(
        api, "domain", None, {"actions": ["submit_feedback", "review_feedback"]}
    )["grant"]
    contract = put(
        api, f"deliveries/{delivery}/feedback", {"terms": terms(source)}, status=201
    )
    assert contract["versions"] == [ref]
    return source, contract, domain, grant


def observation(
    contract, kind="receipt", start=0, end=None, recipient="user", **changes
):
    return {
        "kind": kind,
        "recipient": recipient,
        "deliveryRef": contract["deliveryRef"],
        "versions": contract["versions"],
        "start": str(start),
        "end": str(contract["members"] if end is None else end),
        "observedAt": datetime.now(UTC).isoformat(),
        "basis": "verified external evidence",
    } | changes


def stage(api, source, proofs, token="user", domain=g.A):
    ref = submit(
        api, source, [{"proof": proof} for proof in proofs], domain, count=len(proofs)
    )["submission"]
    grant = g.grant(
        api, "submission", ref, {"read": _PATHS, "project": _PATHS}, domain, token=token
    )["grant"]
    items = [{"position": i, "path": ["proof"]} for i in range(len(proofs))]
    path = f"submissions/{ref}/materials"
    response = put(api, path, {"items": items}, status=201, token=token, domain=domain)
    assert (
        put(api, path, {"items": items}, status=201, token=token, domain=domain)
        == response
    )
    return [item["materialRef"] for item in response["items"]], grant


def verify(api, ref, status=200, token="user", action="verify", domain=g.A, **changes):
    return put(
        api,
        f"materials/{ref}/reviews",
        {"action": action, "basis": "verified"} | changes,
        domain=domain,
        status=status,
        token=token,
    )


def test_collected_scalar_uses_the_exact_processed_delivery_as_version(client, db):
    from . import test_runtime as work

    g.setup_source(client)
    source = proof_source(client)
    g.grant(
        client,
        "domain",
        None,
        {"actions": [*work.RIGHTS, "submit_feedback", "review_feedback"]},
    )
    task = work.submit(client, work.scheduled("value"))
    result = get(client, "tasks/" + task["taskRef"])["outputs"][0]["resultRef"]
    delivery = put(client, "deliveries", {"kind": "result", "resultRef": result})[
        "deliveryRef"
    ]
    contract = put(
        client,
        f"deliveries/{delivery}/feedback",
        {"terms": terms(source, "L1")},
        status=201,
    )
    assert contract["versions"] == [delivery] and contract["members"] == 1
    (item,), _ = stage(client, source, [observation(contract)])
    assert verify(client, item)["feedback"]["verified"] == ["L0", "L1"]
    assert get(client, "deliveries/" + delivery)["feedback"]["missing"] == []


def test_partial_receipt_actual_use_result_window_and_revocation(client, db):
    source, contract, domain, grant = prepare(client)
    delivery = contract["deliveryRef"]
    path = f"deliveries/{delivery}"
    gap = get(client, path)["feedback"]
    assert gap == {
        "commitment": "L3",
        "verified": ["L0"],
        "missing": ["L1", "L2", "L3"],
    }
    proofs = [
        observation(contract, end=1),
        observation(contract, start=1),
        observation(contract, "use"),
    ]
    (first, second, usage), reader = stage(client, source, proofs)
    assert get(client, "materials/" + first) == {
        "materialRef": first,
        "kind": "receipt",
        "status": "pending",
    }
    get(client, "materials/" + first, token="viewer", status=403)
    assert get(client, path)["feedback"] == gap
    assert verify(client, second)["feedback"] == gap
    assert verify(client, first)["feedback"]["verified"] == ["L0", "L1"]
    verify(client, first, status=409)
    assert verify(client, usage)["feedback"]["missing"] == ["L3"]
    window = observation(
        contract,
        "outcome",
        result="negative",
        useRef=usage,
        windowStart=proofs[2]["observedAt"],
        windowEnd=datetime.now(UTC).isoformat(),
    )
    (result,), _ = stage(client, source, [window])
    assert verify(client, result)["feedback"]["missing"] == []
    outcome = get(client, "materials/" + result)
    assert outcome["status"] == "verified" and outcome["reviewedAt"]
    assert outcome["deliveryRef"] == delivery and outcome["feedback"]["missing"] == []
    assert "negative" not in str(outcome)
    assert get(client, path)["feedback"]["verified"] == ["L0", "L1", "L2", "L3"]
    g.change(client, reader, None)
    assert get(client, path)["feedback"] == gap
    get(client, "materials/" + first, status=404)
    assert get(client, "materials/" + result)["feedback"] == gap
    g.change(client, domain, {"actions": ["submit_feedback"]})
    assert "feedback" not in get(client, path)
    get(client, "materials/" + result, status=404)
    g.change(client, grant, None)
    get(client, path, status=404)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.receipt").fetchone() == (4,)


@pytest.mark.parametrize(
    ("result_type", "value"),
    [
        ({"type": "boolean"}, False),
        ({"type": "integer", "minimum": "0", "maximum": "99"}, 0),
        ({"type": "array", "items": _TEXT}, []),
    ],
)
def test_actual_outcome_requires_a_result_but_does_not_judge_it(
    client, result_type, value
):
    source, contract, _, original = prepare(client, result_type=result_type)
    use = observation(contract, "use")
    (usage,), _ = stage(client, source, [use])
    verify(client, usage)
    window = observation(
        contract,
        "outcome",
        useRef=usage,
        windowStart=use["observedAt"],
        windowEnd=datetime.now(UTC).isoformat(),
    )
    submission = submit(
        client,
        source,
        [{"proof": window}, {"proof": window | {"result": value}}],
        count=2,
    )["submission"]
    g.grant(client, "submission", submission, {"read": _PATHS, "project": _PATHS})
    url = f"submissions/{submission}/materials"
    rejected = put(
        client, url, {"items": [{"position": 0, "path": ["proof"]}]}, status=422
    )
    assert rejected["reason"] == "invalid_material"
    (accepted,) = put(
        client, url, {"items": [{"position": 1, "path": ["proof"]}]}, status=201
    )["items"]
    ref = accepted["materialRef"]
    assert verify(client, ref)["feedback"]["verified"] == ["L0", "L2", "L3"]
    path = "materials/" + ref
    observed = get(client, path)
    assert observed["status"] == "verified" and "result" not in observed
    g.change(client, original, None)
    get(client, path, status=404)


@pytest.mark.parametrize("operation", ["review", "inspect"])
def test_feedback_access_lost_while_checking_original_delivery(
    client, db, monkeypatch, operation
):
    source, agreement, role, _ = prepare(client)
    (ref,), _ = stage(client, source, [observation(agreement)])
    if operation == "inspect":
        verify(client, ref)
    original = feedback.queries.verify_in
    with (
        g.TestClient(service_app(db.settings)) as officer,
        monkeypatch.context() as changes,
    ):

        def revoke_after_check(tx, ctx, delivery):
            detail = original(tx, ctx, delivery)
            g.change(officer, role, {"actions": ["submit_feedback"]})
            return detail

        changes.setattr(feedback.queries, "verify_in", revoke_after_check)
        if operation == "review":
            verify(client, ref, status=404)
        else:
            get(client, "materials/" + ref, status=404)
    assert "feedback" not in get(client, "deliveries/" + agreement["deliveryRef"])
    with db.transaction() as tx:
        count = int(operation == "inspect")
        assert tx.execute(
            """SELECT (SELECT count(*) FROM service.receipt),
                      (SELECT count(*) FROM ingestion.material_review)"""
        ).fetchone() == (count, count)
        assert tx.execute(
            """SELECT count(*) FROM governance.audit
               WHERE action='review_feedback' AND result='denied'"""
        ).fetchone() == (1,)


def test_receipt_must_not_precede_the_confirmed_delivery(client):
    source, contract, _, _ = prepare(client)
    issued = get(client, "deliveries/" + contract["deliveryRef"])["confirmedAt"]
    before = datetime.fromisoformat(issued) - timedelta(microseconds=1)
    (early, on_time), _ = stage(
        client,
        source,
        [
            observation(contract, observedAt=before.isoformat()),
            observation(contract, observedAt=issued),
        ],
    )
    assert verify(client, early, status=409)["reason"] == "evidence_mismatch"
    assert "L1" in verify(client, on_time)["feedback"]["verified"]


def test_wrong_version_missing_owner_and_partial_authority_are_never_proof(client, db):
    source, contract, _, _ = prepare(client)
    proofs = [
        observation(contract, versions=[str(uuid4())]),
        observation(contract, recipient="viewer"),
        observation(contract, end=3),
    ]
    staged, _ = stage(client, source, proofs)
    for ref in staged:
        assert verify(client, ref, status=409)["reason"] == "evidence_mismatch"
    assert verify(client, staged[0], action="reject")["action"] == "reject"
    rejected = get(client, "materials/" + staged[0])
    assert rejected["status"] == "rejected" and "feedback" not in rejected
    original = observation(contract)
    original["deliveryRef"] = str(uuid4())
    (pending,), _ = stage(client, source, [original])
    verify(client, pending, status=404)
    verify(client, staged[1], token="viewer", status=403)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.receipt").fetchone() == (0,)
        assert tx.execute(
            "SELECT count(*) FROM ingestion.material_review"
        ).fetchone() == (1,)


def test_partial_withdrawal_preserves_independent_material_in_same_batch(client, db):
    from . import test_lineage as lineage

    source, contract, _, _ = prepare(client)
    lineage.authorize(client)
    proofs = [
        observation(contract, end=1),
        observation(contract, start=1),
        observation(contract, "use"),
    ]
    refs, _ = stage(client, source, proofs)
    for ref in refs[:2]:
        verify(client, ref)
    path = "deliveries/" + contract["deliveryRef"]
    assert get(client, path)["feedback"]["verified"] == ["L0", "L1"]
    with db.transaction() as tx:
        submission = tx.execute(
            "SELECT submission_id FROM ingestion.material WHERE id=%s", (refs[1],)
        ).fetchone()[0]
    lineage.stop(client, submission, {"position": 1})
    assert get(client, path)["feedback"]["verified"] == ["L0"]
    assert get(client, "materials/" + refs[0])["status"] == "verified"
    get(client, "materials/" + refs[1], status=404)
    verify(client, refs[2])
    summary = get(client, path)["feedback"]
    assert summary["verified"] == ["L0", "L2"] and summary["missing"] == ["L1", "L3"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.receipt").fetchone() == (3,)


def test_l0_without_agreement_has_no_extra_responsibility(client):
    ref = str(g.load_batch(client))
    g.grant(client, "submission", ref, permissions())
    issued = query(client, known(ref, ("name",)))
    detail = get(client, "deliveries/" + issued["deliveryRef"])
    assert (
        detail["evidence"] == "L0"
        and not detail["missing"]
        and "feedback" not in detail
    )


def test_early_materials_wait_for_their_own_delivery_and_verified_use(client, db):
    original = str(g.load_batch(client))
    g.grant(client, "submission", original, permissions())
    delivery = query(client, known(original, ("name",)))["deliveryRef"]
    path = "deliveries/" + delivery
    detail = get(client, path)
    source = proof_source(client)
    g.grant(client, "domain", None, {"actions": ["submit_feedback", "review_feedback"]})
    target = {
        "deliveryRef": delivery,
        "versions": [original],
        "members": detail["providedMembers"],
    }
    used = observation(target, "use", observedAt=detail["confirmedAt"])
    (usage,), _ = stage(client, source, [used])
    observed = observation(
        target,
        "outcome",
        useRef=usage,
        result="adverse",
        windowStart=used["observedAt"],
        windowEnd=datetime.now(UTC).isoformat(),
    )
    (outcome,), _ = stage(client, source, [observed])
    assert verify(client, usage, status=409)["reason"] == "evidence_not_bound"
    assert get(client, "materials/" + usage)["status"] == "pending"
    assert "feedback" not in get(client, path)
    put(client, path + "/feedback", {"terms": terms(source)}, status=201)
    assert verify(client, outcome, status=409)["reason"] == "use_unproven"
    assert get(client, "materials/" + outcome)["status"] == "pending"
    assert get(client, path)["feedback"]["verified"] == ["L0"]
    verify(client, usage)
    summary = verify(client, outcome)["feedback"]
    assert summary["verified"] == ["L0", "L2", "L3"] and summary["missing"] == ["L1"]
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT (SELECT count(*) FROM service.delivery),
                      (SELECT count(*) FROM ingestion.material_review),
                      (SELECT count(*) FROM service.receipt)"""
        ).fetchone() == (1, 2, 2)


def test_position_grant_limits_material_reads_and_preserves_audit(client, db):
    binding, contract, _, _ = prepare(client)
    submission = submit(
        client,
        binding,
        [{"proof": observation(contract, "use")}, {"proof": observation(contract)}],
        count=2,
    )["submission"]
    g.grant(
        client,
        "submission",
        submission,
        {"read": _PATHS, "project": _PATHS, "positions": [1], "maxMembers": 1},
    )
    url = f"submissions/{submission}/materials"
    blocked = {"position": 0, "path": ["proof"]}
    allowed = {"position": 1, "path": ["proof"]}
    put(client, url, {"items": [blocked]}, status=404)
    put(client, url, {"items": [allowed, blocked]}, status=404)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM ingestion.material").fetchone() == (0,)
    (material,) = put(client, url, {"items": [allowed]}, status=201)["items"]
    assert material["kind"] == "receipt"
    assert verify(client, material["materialRef"])["feedback"]["verified"] == [
        "L0",
        "L1",
    ]
    with db.transaction() as tx:
        successful = tx.execute(
            """SELECT details->'positions' FROM governance.audit WHERE action='project'
            AND result='allowed' AND target->>'ref'=%s""",
            (submission,),
        ).fetchall()
        assert successful == [([1],), ([1],)]


def test_pending_l3_and_complete_l0_both_require_external_disposition(client):
    from . import test_lineage as lineage

    _, contract, _, _ = prepare(client)
    ref = contract["versions"][0]
    l0 = query(client, known(ref, ("name",)))["deliveryRef"]
    l3 = contract["deliveryRef"]
    assert "feedback" not in get(client, "deliveries/" + l0)
    assert get(client, "deliveries/" + l3)["feedback"]["missing"] == ["L1", "L2", "L3"]
    lineage.authorize(client)
    stop = lineage.stop(client, ref, {"path": ["name"]})
    inventory = lineage.inventory(client, stop)
    assert inventory["pendingExternal"] == 2
    assert {row["deliveryRef"] for row in inventory["items"]} == {l0, l3}
    query(client, known(ref, ("name",)), 403)
