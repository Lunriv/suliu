"""U09 → U03。已采纳判断是一条受限输入，复算和反馈均不创造新的原始观察。"""

from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

from . import test_analytics as a
from . import test_feedback as feedback
from . import test_governance as governance
from .test_analytics_dispatch import change_before_send
from .test_calculations import request_for
from .test_lineage import authorize, trace
from .test_retrieval import access, call, load

db = a.db
client = a.client

ACTIONS = [*a.OWNER, "evaluate"]


def target(adopted, claim):
    return {
        "kind": "finding",
        "ref": adopted["findingRef"],
        "revision": adopted["revision"],
        "claimRef": claim["claimRef"],
    }


def calculation(source, *fields):
    req = request_for("", "value")
    req["inputs"][0]["target"] = source
    if fields:
        req["definition"]["nodes"][0]["ports"][0]["outputs"] = [
            {"key": field, "expr": [field]} for field in fields
        ]
    return {"evaluation": req}


def test_finding_input_honors_exact_revision_feedback_and_original_evidence(client, db):
    binding = a.numeric_source(
        client, actions=[*ACTIONS, "submit_feedback", "review_feedback"]
    )
    first, _ = a.batch(client, binding, 1, [7, 9])
    holdout, _ = a.batch(client, binding, 3, [6, 9])
    draft = a.reserve_claim(client, first, holdout)
    pending = a.issue(client, [a.member(draft)])
    old = calculation(target(pending, draft))
    assert "calculationInput" not in a.finding(client, pending)["claims"][0]
    call(client, "evaluations", old, 409)
    confirmed = a.assess(client, draft, holdout)
    active = a.issue(client, [a.member(confirmed)], pending)
    part = a.finding(client, active)["claims"][0]["calculationInput"]
    assert part["target"] == target(active, confirmed)
    shape = part["descriptor"]
    assert (
        shape["grain"] == "assessment"
        and shape["fields"]["value"]["value"]["unit"] == "m"
    )
    call(client, "evaluations", old, 409)
    expected = {
        "value": "7.5",
        "observed": "2",
        "independentWindows": "1",
        "threshold": "5",
        "statistic": "mean",
    }
    body = calculation(part["target"], *expected)
    source = feedback.proof_source(client)
    result = call(
        client,
        "queries",
        body | {"kind": "calculation", "feedback": feedback.terms(source, "L1")},
    )
    (output,) = result["outputs"]
    assert output["rows"] == [expected]
    assert output["resolvedInputs"][0]["target"] == part["target"]
    assert output["evidence"]["newObservation"] is False
    assert output["evidence"]["assessmentRef"] == confirmed["assessmentRef"]
    delivery = result["deliveryRef"]
    (proof,), _ = feedback.stage(
        client,
        source,
        [
            feedback.observation(
                {"deliveryRef": delivery, "versions": [delivery], "members": 1}
            )
        ],
    )
    assert feedback.verify(client, proof)["feedback"]["missing"] == []
    authorize(client)
    (report,) = trace(client, delivery, "delivery")["items"]
    assert report["query"]["findingRef"] == active["findingRef"]
    assert report["query"]["claimRef"] == draft["claimRef"]
    assert report["processedOutputs"][0]["key"] == "value"
    assert len(report["processingInputs"]) == 2
    for material in (first, holdout):
        page = trace(client, material["target"]["ref"], scope={"path": ["x"]})
        assert delivery in {entry["deliveryRef"] for entry in page["items"]}
    repeated = a.assess(client, confirmed)
    assert repeated["independence"] == "repeat" and repeated["independentWindows"] == 1
    assert repeated["observedGroups"] == 4
    assert call(client, "evaluations", body)["outputs"][0]["rows"] == [expected]
    a.issue(client, [a.member(repeated)], active)
    call(client, "evaluations", body, 409)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM analytics.assessment").fetchone() == (
            3,
        )


def test_recurring_values_are_only_calculable_as_exact_ratios(client):
    binding = a.numeric_source(client, actions=ACTIONS)
    first, _ = a.batch(client, binding, 1, [6, 7, 7])
    claim = a.analyze(client, first, criterion=a.RULE)
    issued = a.issue(client, [a.member(claim)])
    item = target(issued, claim)
    body = calculation(item, "value", "numerator", "denominator")
    result = call(client, "evaluations", body)
    (row,) = result["outputs"][0]["rows"]
    assert row == {"value": None, "numerator": "20", "denominator": "3"}
    for changed in (
        {"ref": result["deliveryRef"]},
        {"ref": str(uuid4())},
        {"claimRef": str(uuid4())},
        {"revision": 2},
    ):
        call(client, "evaluations", calculation(item | changed), 404)
    for changed in (
        {"mode": "reference", "expiresAt": "2040-01-01T00:00:00Z"},
        {"reuse": str(uuid4())},
    ):
        refused = deepcopy(body)
        refused["evaluation"]["outputs"][0].update(changed)
        call(client, "evaluations", refused, 422)
    mixed = deepcopy(body)
    mixed["evaluation"]["inputs"].append(
        {"source": {"role": "new"}, "target": first["target"]}
    )
    call(client, "evaluations", mixed, 422)
    call(
        client,
        "analyses",
        {
            "inputs": [{"role": "result", "ordinal": 0, "target": item}],
            "method": "describe",
            "measure": ["value"],
        },
        422,
    )


def test_no_computation_offer_without_both_actions(client):
    binding = a.numeric_source(client)
    first, _ = a.batch(client, binding, 1, [7, 9])
    claim = a.analyze(client, first, criterion=a.RULE)
    adopted = a.issue(client, [a.member(claim)])
    (entry,) = a.finding(client, adopted)["claims"]
    assert "judgment" in entry and "calculationInput" not in entry
    assert (
        call(client, "evaluations", calculation(target(adopted, claim)), 404)["reason"]
        == "not_found"
    )


def test_returned_finding_material_cannot_confirm_itself_with_new_keys(client):
    proof = {
        "value": {"type": "object", "fields": feedback._FIELDS | {"result": a.AMOUNT}},
        "required": False,
    }
    binding = a.numeric_source(
        client,
        actions=[*ACTIONS, "submit_feedback", "review_feedback"],
        fields={"proof": proof},
    )
    first, _ = a.batch(client, binding, 1, [7, 8])
    claim = a.analyze(client, first, criterion=a.RULE)
    adopted = a.issue(client, [a.member(claim)])
    issued = call(
        client,
        "evaluations",
        calculation(target(adopted, claim))
        | {
            "feedback": feedback.terms(binding),
        },
    )
    delivery = issued["deliveryRef"]
    summary = issued["outputs"][0]["rows"][0]["display"]
    agreement = {"deliveryRef": delivery, "versions": [delivery], "members": 1}

    def submit_materials(start, proofs):
        rows = [
            {"id": i, "proof": value, "x": str(i)}
            for i, value in enumerate(proofs, start)
        ]
        src, _ = load(
            client, binding, rows, permissions=access([["id"], ["x"], *feedback._PATHS])
        )
        submission = src["target"]["ref"]
        items = [{"position": i, "path": ["proof"]} for i in range(len(rows))]
        receipt = feedback.put(
            client, f"submissions/{submission}/materials", {"items": items}, status=201
        )
        return src, [item["materialRef"] for item in receipt["items"]]

    use = feedback.observation(agreement, "use")
    _, (used,) = submit_materials(10, [use])
    feedback.verify(client, used)
    outcome = feedback.observation(
        agreement,
        "outcome",
        useRef=used,
        result=summary,
        windowStart=use["observedAt"],
        windowEnd=datetime.now(UTC).isoformat(),
    )
    returned, materials = submit_materials(20, [outcome, outcome])
    for material in materials:
        assert "L3" in feedback.verify(client, material)["feedback"]["verified"]
    screen, _ = load(
        client,
        binding,
        [
            {"id": 11, "proof": {"result": "6"}},
            {"id": 12, "proof": {"result": "9"}},
        ],
        permissions=access([["id"], ["proof", "result"]]),
    )
    candidate = call(
        client,
        "analyses",
        {
            "inputs": [screen],
            "method": "describe",
            "measure": ["proof", "result"],
            "criterion": a.RULE | {"independentBy": ["id"]},
            "confirmation": returned,
        },
    )
    checked = a.assess(client, candidate, returned)
    assert checked["result"]["mean"] == summary
    assert (
        checked["verdict"] == "inconclusive" and checked["independence"] == "unproven"
    )
    assert checked["observedGroups"] == 2 and checked["independentWindows"] == 0
    # 同批其他字段的原始测量不因材料共存就失去独立性。
    separate, _ = submit_materials(30, [outcome, outcome])
    tested = a.assess(client, a.reserve_claim(client, first, separate), separate)
    assert tested["verdict"] == "supported" and tested["independentWindows"] == 1


def test_revoke_a_finding_or_its_source_before_sending_a_calculation(
    client, db, monkeypatch
):
    binding = a.numeric_source(client, actions=ACTIONS)
    first, _ = a.batch(client, binding, 1, [7, 9])
    second, permission = a.batch(client, binding, 3, [6, 9])
    for index, item in enumerate((first, second)):
        claim = a.analyze(client, item, criterion=a.RULE)
        adopted = a.issue(client, [a.member(claim)])
        body = calculation(target(adopted, claim))

        def revoke(api, *, withdraw=index == 0, finding=adopted["findingRef"]):
            if withdraw:
                call(
                    api,
                    f"findings/{finding}/revisions",
                    {
                        "previous": 1,
                        "decision": "withdraw",
                        "basis": "reviewed",
                    },
                    201,
                )
            else:
                governance.change(api, permission, None)

        with change_before_send(monkeypatch, db, revoke):
            blocked = call(client, "evaluations", body, 404)
            assert "outputs" not in blocked
        call(client, "evaluations", body, 409 if index == 0 else 404)
