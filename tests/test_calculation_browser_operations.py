"""只用公开凭据和独立库核对检索、复验、正式发现与后台结算。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from . import test_analytics as analytics
from . import test_feedback as feedback
from . import test_governance as g
from . import test_retrieval as retrieval
from . import test_runtime as runtime
from . import test_runtime_budget as budgets
from . import test_runtime_change as change
from . import test_supply as supply
from .test_calculation_browser import browser
from .test_materializations import later
from .test_service import AUTH, USE, get, known, permissions, query
from .test_sources import submit

db = retrieval.db
client = retrieval.client


def test_search_pages_workbench(client, db):
    binding = retrieval.source(
        client, {"body": retrieval.TEXT, "ok": retrieval.BOOL}, ["search"]
    )
    item, grant = retrieval.load(
        client,
        binding,
        [
            {"body": "secret amber light amber light amber light", "ok": False},
            {"body": "amber light", "ok": True},
            {"body": "amber light amber light", "ok": True},
        ],
        retrieval.access([["body"]])
        | {
            "read": [["body"], ["ok"]],
            "internal": [{"path": ["ok"], "value": True}],
        },
    )
    data = browser(
        db.settings, script="search-pages", ref=item["target"]["ref"], grant=grant
    )
    first, tail = data["first"], data["tail"]
    assert first["deliveryRef"] != tail["deliveryRef"]
    assert first["counts"]["candidates"] == tail["counts"]["candidates"] == 2
    assert first["counts"]["returned"] == tail["counts"]["returned"] == 1
    assert [row["rank"] for row in first["result"] + tail["result"]] == [1, 2]
    assert first["truncated"] and not tail["truncated"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (3,)


def test_registered_search_workbench(client, db):
    with db.transaction() as tx:
        retrieval.enable_vector(tx)
    binding = retrieval.source(
        client,
        {"body": retrieval.TEXT, "vec": retrieval.VECTOR, "space": retrieval.TEXT},
        ["search", "register_search_space"],
    )
    rows = [
        {"body": body, "vec": vec, "space": retrieval.CONTRACT["key"]}
        for body, vec in [
            ("sample sample", ["0", "1"]),
            ("sample", ["0.8", "0.6"]),
            ("other", ["1", "0"]),
            ("no vector", None),
        ]
    ]
    item, _ = retrieval.load(client, binding, rows)
    result = browser(
        db.settings,
        script="vector",
        ref=item["target"]["ref"],
        contract=retrieval.CONTRACT,
    )
    vector, hybrid = result["vector"], result["hybrid"]
    assert vector["space"] == hybrid["space"] == result["registered"]["space"]
    assert vector["counts"]["rows"] == 4 and vector["counts"]["withVector"] == 3
    assert [hit["location"]["record"] for hit in vector["result"]] == [2, 1, 0]
    assert [hit["text"] for hit in hybrid["result"]] == [
        "sample sample",
        "sample",
        "other",
    ]
    assert hybrid["result"][0]["score"] == pytest.approx(1 / 61 + 1 / 63)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (2,)


def test_media_changes_workbench(client, db):
    fields = {
        "body": retrieval.TEXT,
        "asset": retrieval.TEXT,
        "left": retrieval.INT,
        "top": retrieval.INT,
        "right": retrieval.INT,
        "bottom": retrieval.INT,
    }
    binding = retrieval.source(client, fields, ["search"])
    rows = [
        {
            "body": "edge" if left == 0 else "other",
            "asset": asset,
            "left": left,
            "right": left + 10,
            "top": 0,
            "bottom": 10,
        }
        for asset, left in [("v1", 0), ("v1", 10), ("v1", 20), ("v2", 10)]
    ]
    item, _ = retrieval.load(
        client, binding, rows, retrieval.access([[k] for k in fields])
    )
    data = browser(db.settings, script="media", ref=item["target"]["ref"])
    assert data["image"]["affectedUnits"] == data["audio"]["affectedUnits"] == [1]
    assert data["video"]["affectedUnits"] == [1, 2]
    for page in data.values():
        assert page["counts"]["rows"] == 4
        assert [hit["unit"] for hit in page["result"]] == [0]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT query_basis#>'{basis,affectedUnits}' FROM service.handoff WHERE id=%s",
            (data["video"]["deliveryRef"],),
        ).fetchone() == ([1, 2],)


def test_finding_input_workbench(client, db):
    binding = analytics.numeric_source(client, actions=[*analytics.OWNER, "evaluate"])
    first, _ = analytics.batch(client, binding, 1, [6, 7, 7])
    claim = analytics.analyze(client, first, criterion=analytics.RULE)
    issued = analytics.issue(client, [analytics.member(claim)])
    data = browser(db.settings, script="finding", issue=issued)
    assert data["answer"]["outputs"][0]["rows"] == [
        {"value": None, "numerator": "20", "denominator": "3"}
    ]
    assert data["count"]["outputs"][0]["rows"] == [{"count": "1"}]
    for name in ("answer", "count"):
        output = data[name]["outputs"][0]
        assert output["evidence"]["assessmentRef"] == claim["assessmentRef"]
        assert output["evidence"]["newObservation"] is False
        assert output["resolvedInputs"][0]["target"] == {
            "kind": "finding",
            "ref": issued["findingRef"],
            "revision": issued["revision"],
            "claimRef": claim["claimRef"],
        }
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM analytics.assessment").fetchone() == (
            1,
        )


def test_contribution_workbench(client, db):
    binding = analytics.numeric_source(
        client, fields={"period": retrieval.TEXT, "category": analytics.GROUP}
    )
    values = [
        ("a", "old", "10"),
        ("b", "old", "20"),
        ("a", "new", "15"),
        ("b", "new", "15"),
        ("b", "other", "200"),
    ]
    item, _ = retrieval.load(
        client,
        binding,
        [
            {"id": i, "x": amount, "period": period, "category": category}
            for i, (category, period, amount) in enumerate(values)
        ],
    )
    data = browser(db.settings, script="groups", ref=item["target"]["ref"])
    contribution = data["groups"]["result"]
    assert contribution["change"] == contribution["residual"] == "0"
    assert contribution["unassigned"] == 1
    assert {row["change"] for row in contribution["groups"]} == {"5", "-5"}
    assert data["frequencies"]["result"]["frequencies"] == [
        {"value": "b", "count": 3},
        {"value": "a", "count": 2},
    ]


def test_measurement_workbench(client, db):
    binding = analytics.numeric_source(
        client,
        actions=[*analytics.OWNER, "search", "explore"],
        fields={"body": retrieval.TEXT},
    )

    def sample(start, amounts):
        source, _ = retrieval.load(
            client,
            binding,
            [
                {"id": start + i, "x": v, "body": text}
                for i, (v, text) in enumerate(zip(amounts, ["ab 分段", "cde"]))
            ],
        )
        return source["target"]["ref"]

    ref = sample(1, ["8.00009", "9.00001"])
    confirmation = sample(3, ["6", "8"])
    data = browser(db.settings, script="analysis", ref=ref, confirmation=confirmation)
    assert len(data["search"]["result"]) == 1
    assert data["initial"]["verdict"] == "inconclusive"
    assert data["recheck"]["verdict"] == "supported"
    assert data["recheck"]["independence"] == "isolated"
    assert data["finding"]["status"] == "active"
    assert (
        data["finding"]["claims"][0]["assessmentRef"]
        == data["recheck"]["assessmentRef"]
    )
    assert data["explore"]["reason"] == "budget_missing"
    assert "deliveryRef" not in data["explore"]
    for name in ("search", "initial", "recheck", "finding"):
        delivery = get(client, "deliveries/" + data[name]["deliveryRef"])
        assert delivery["evidence"] == "L0"


@pytest.mark.parametrize("resume", [True, False])
def test_deferred_workbench(client, db, resume):
    runtime.enable(client)
    account = budgets.create_budget(
        client, amount="1", kind="evaluation", maxConcurrency=None
    )
    ticket = runtime.submit(client, runtime.scheduled("first", "second"))
    path = "runs/" + ticket["runRef"]
    initial = get(client, path)
    assert initial["status"] == "deferred" and initial["remaining"] == ["second"]
    data = browser(
        db.settings,
        script="deferred",
        resume=resume,
        account=str(account),
        task=ticket["taskRef"],
        run=ticket["runRef"],
    )
    final = get(client, path)
    assert final == data["latest"]
    assert final["status"] == ("completed" if resume else "cancelled")
    assert final["outputs"][:1] == initial["outputs"]
    assert len(final["attempts"]) == len(final["outputs"]) == (2 if resume else 1)
    assert budgets.balance(client, account)["settled"] == ("2" if resume else "1")
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone()[0] == 0


def test_port_progress_workbench(client, db):
    runtime.enable(client)
    ticket = runtime.submit(client, runtime.scheduled(*(f"part{i}" for i in range(12))))
    path = "tasks/" + ticket["taskRef"]
    progress = client.get("/api/v1/" + path, headers=AUTH, params=USE)
    assert progress.status_code == 200 and progress.json()["status"] == "completed"
    settings = db.settings.model_copy(
        update={"max_response_bytes": len(progress.content) - 1}
    )
    data = browser(
        settings, script="port", task=ticket["taskRef"], run=ticket["runRef"]
    )
    assert data["one"] == get(client, path, port="part8")
    assert data["two"] == get(client, "runs/" + ticket["runRef"], port="part3")
    assert data["one"]["outputs"] != data["two"]["outputs"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)


def test_running_workbench(client, db):
    runtime.enable(client)
    now = datetime.now(UTC)
    data = browser(
        db.settings,
        script="running",
        startsAt=(now - timedelta(minutes=30)).isoformat(),
        endsAt=(now + timedelta(minutes=30)).isoformat(),
        expires=runtime.expiry(),
    )
    state = get(client, "runs/" + data["first"]["runRef"])
    second = get(client, "tasks/" + data["first"]["taskRef"])
    assert state["runNumber"] == 1 and second["runNumber"] == 2
    assert second["status"] == "completed"
    assert state["outputs"][0]["resultRef"] != data["closedRef"]
    assert second["outputs"][0]["unavailableReason"] == "closed"
    assert not second["outputs"][0].get("resultRef")
    assert budgets.balance(client, data["budget"]["budgetRef"])["settled"] == "2"
    assert data["taken"]["deliveryRef"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.run_output").fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (1,)
        assert tx.execute(
            "SELECT result_id::text FROM service.delivery_input"
        ).fetchall() == [(state["outputs"][0]["resultRef"],)]


def test_feedback_workbench(client, db):
    source, contract, _, _ = feedback.prepare(client)
    another = query(client, known(contract["versions"][0], ("name",)))
    material = submit(
        client, source, [{"proof": feedback.observation(contract)}], count=1
    )["submission"]
    g.grant(
        client,
        "submission",
        material,
        {"read": feedback._PATHS, "project": feedback._PATHS},
    )
    data = browser(
        db.settings,
        script="feedback",
        source=source,
        delivery=another["deliveryRef"],
        material=material,
    )
    assert data["bound"]["level"] == "L1"
    assert data["pending"]["status"] == "pending"
    assert data["final"]["status"] == "verified"
    assert data["pending"]["materialRef"] == data["final"]["materialRef"]
    assert data["final"]["deliveryRef"] == contract["deliveryRef"]
    assert data["checked"]["deliveryRef"] == contract["deliveryRef"]
    assert data["checked"]["feedback"]["verified"] == ["L0", "L1"]
    assert data["checked"]["feedback"]["missing"] == ["L2", "L3"]
    assert get(client, "deliveries/" + another["deliveryRef"])["feedback"][
        "missing"
    ] == ["L1"]


def test_pre_delivery_terms_workbench(client, db):
    ref = str(g.load_batch(client))
    g.grant(client, "submission", ref, permissions())
    source = feedback.proof_source(client)
    g.grant(
        client, "domain", None, {"actions": ["review_feedback", "evaluate", "retain"]}
    )
    data = browser(
        db.settings,
        script="terms",
        ref=ref,
        expires=later(),
        terms=feedback.terms(source, "L2"),
    )
    assert len(set(data.values())) == 5
    for issued in data.values():
        detail = get(client, "deliveries/" + issued)
        assert detail["feedback"]["commitment"] == "L2"
        assert detail["feedback"]["missing"] == ["L1", "L2"]
        assert detail["feedback"]["verified"] == ["L0"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (5,)
        assert tx.execute(
            "SELECT count(*) FROM service.feedback_contract"
        ).fetchone() == (5,)


def test_supply_terms_workbench(client, db):
    _, _, dataset, _, adopted, _ = supply.setup(client, db)
    selection = supply.publish(client, dataset, adopted["content"])
    source = feedback.proof_source(client)
    g.grant(client, "domain", None, {"actions": ["review_feedback"]}, token="owner")
    data = browser(
        db.settings,
        script="terms",
        token="owner",
        ref=dataset,
        supply=True,
        terms=feedback.terms(source, "L3")
        | {
            "windowStart": "2026-12-01T00:00:00.000001Z",
            "windowEnd": "2026-12-08T00:00:00Z",
        },
    )
    detail = get(client, "deliveries/" + data["supply"], token="owner")
    assert detail["supplySelection"] == selection["selection"]
    assert detail["feedback"]["missing"] == ["L1", "L2", "L3"]


def test_change_review_workbench(client, db):
    body, selected, _, target, _, _ = change.prepare(client, db)
    data = browser(
        db.settings,
        script="change",
        token="owner",
        original=body,
        target=target,
        selection=selected["selection"],
        key=supply.request(client, target)["projection"][0]["key"],
    )
    closed = get(client, "changes/" + data["report"]["changeRef"], token="owner")
    assert data["report"] == closed
    assert closed["status"] == "closed" and closed["after"] == "unchanged"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.selection").fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM service.receipt").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (3,)


def test_usage_workbench(client, db):
    g.grant(client, "domain", None, {"actions": ["manage_budget"]})
    account = budgets.create_budget(client)
    rows = budgets.create_budget(client, unit="observations")
    original, work = g.ctx(), uuid4()
    with db.transaction() as tx:
        budgets.reserve(
            tx, original, work, {"evaluations": Decimal(4), "observations": Decimal(3)}
        )
    data = browser(
        db.settings, script="usage", request=original.request_ref, work=str(work)
    )
    assert {unit["unit"]: unit["actual"] for unit in data["partial"]["units"]} == {
        "evaluations": None,
        "observations": "0",
    }
    assert data["final"] == get(client, "usage/" + str(work))
    assert budgets.balance(client, account)["settled"] == "2"
    assert budgets.balance(client, rows)["available"] == "10"


def test_continuous_supply_workbench(client, db):
    subscription_journey(client, db)


def subscription_journey(client, db):
    _, _, target, _, adopted, _ = supply.setup(client, db)
    published = supply.publish(client, target, adopted["content"])
    g.grant(client, "domain", None, {"actions": ["subscribe"]}, token="owner")
    data = browser(
        db.settings,
        script="subscription",
        token="owner",
        target=target,
        expires=runtime.expiry(),
    )
    assert data["subscribed"]["baselineRef"] == published["selection"]
    assert data["notified"]["eventId"] == published["selection"]
    assert data["notified"]["acknowledgedAt"]
    assert data["batch"]["change"] == "snapshot"
    cursor = data["progress"]["partitions"][0]
    assert cursor["nextRead"] == 1
    assert cursor["nextReceipt"] == cursor["nextUse"] == 0
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (1,)
