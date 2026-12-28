"""真实客户端核查交付血缘、数据画像和发现采纳后的证据。"""

from datetime import UTC, datetime

from . import test_analytics as analysis
from . import test_analytics_exploration as exploration
from . import test_feedback as proof
from . import test_finding_value as finding
from . import test_lineage_export as lineage
from . import test_profiles as profiles
from .test_calculation_browser import browser
from .test_calculations import request_for
from .test_materializations import later
from .test_retrieval import TEXT, access, call, load

db, client = analysis.db, analysis.client


def test_export_only_delivery_events_workbench(client, db):
    submission, delivery = lineage.setup(client)
    result = browser(
        db.settings, script="lineage-export", delivery=delivery, submission=submission
    )
    assert result["events"] == lineage.export(client, delivery)["events"]


def test_external_correspondence_kept_separate_workbench(client, db):
    submission, delivery, observation = lineage.observed(client)
    result = browser(
        db.settings,
        script="lineage-export",
        delivery=delivery,
        submission=submission,
        observation=observation,
    )
    assert result["events"] == lineage.export(client, delivery)["events"]
    assert observation not in str(result) and submission not in str(result)


def test_explicit_delivery_destination_workbench(client, db):
    _, delivery, observation = lineage.setup_destination(client)
    result = browser(
        db.settings, script="destination", delivery=delivery, observation=observation
    )
    assert (
        result["events"]
        == lineage.export(client, delivery, output="destination")["events"]
    )
    assert observation not in str(result["events"])
    assert lineage.get(client, "deliveries/" + delivery)["evidence"] == "L0"


def test_profile_question_to_independent_exploration_workbench(client, db):
    source = analysis.numeric_source(client, actions=exploration.ACTIONS)
    current, _ = analysis.batch(client, source, 1, [1, 2, 2, 10, 11])
    held, _ = analysis.batch(client, source, 6, [3, 4, 5])
    prior, _ = analysis.batch(client, source, 9, [1, 1, 1])
    profiles.budget(client)
    result = browser(
        db.settings,
        script="profiles",
        current=current["target"]["ref"],
        prior=prior["target"]["ref"],
        held=held["target"]["ref"],
    )
    assert result["first"]["cost"] == {"observations": 8, "evaluations": 2}
    assert result["reused"]["cost"] == {"observations": 0, "evaluations": 0}
    assert result["explore"]["validation"]["independentWindows"] == 1
    assert result["explore"]["validation"]["verdict"] == "supported"
    assert result["explore"]["reason"] == "independent_check_complete"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM analytics.finding").fetchone() == (0,)


def test_changes_pin_both_historical_profiles_workbench(client, db):
    dataset, _, selections = profiles.setup_profile_dataset(
        client, db, series=(("10", "15"), ("12", "35"), ("99", "99")), scope="north"
    )
    profiles.budget(client)
    result = browser(
        db.settings, script="profile-selection", dataset=dataset, selections=selections
    )
    assert result["current"]["input"]["target"]["selections"] == [selections[1]]
    assert result["reference"]["input"]["target"]["selections"] == [selections[0]]
    assert result["current"]["fields"][0]["maximum"] == "35"
    assert result["reference"]["fields"][0]["maximum"] == "15"


def test_profile_explicit_length_exact_numbers_and_retained_input_workbench(client, db):
    source = analysis.numeric_source(
        client,
        actions=[*exploration.ACTIONS, "retain", "evaluate"],
        fields={"textual": TEXT, "hidden": TEXT},
    )
    values = [
        {"x": "9007199254740993.001"},
        {"x": "-9007199254740992.999"},
        {"x": "0"},
        {},
        {"x": None},
    ]
    item, _ = load(
        client,
        source,
        [
            row | {"id": i, "textual": "样本原文", "hidden": "另外内容"}
            for i, row in enumerate(values, 1)
        ],
        access([["id"], ["x"], ["textual"]]),
    )
    target = item["target"]["ref"]
    request = request_for(target, "x")
    request["outputs"] = [{"key": "x", "mode": "reference", "expiresAt": later()}]
    retained = call(client, "evaluations", {"evaluation": request})["outputs"][0][
        "resultRef"
    ]
    profiles.budget(client)
    result = browser(
        db.settings, script="profile-inputs", target=target, retained=retained
    )
    assert result["retained"]["input"]["target"] == {"kind": "result", "ref": retained}
    assert result["retained"]["fields"][0]["meanFraction"] == {
        "numerator": "1",
        "denominator": "1500",
    }


def test_profile_partial_budget_reports_cost_without_delivery_workbench(client, db):
    source = analysis.numeric_source(client, actions=exploration.ACTIONS)
    current, _ = analysis.batch(client, source, 1, [1, 2])
    prior, _ = analysis.batch(client, source, 1, [2, 3])
    profiles.budget(client, amount=2)
    result = browser(
        db.settings,
        script="profile-inputs",
        target=current["target"]["ref"],
        prior=prior["target"]["ref"],
    )
    assert result["deferred"]["cost"] == {"observations": 2, "evaluations": 1}
    assert len(result["deferred"]["workRefs"]) == 1
    assert "deliveryRef" not in result["deferred"]


def test_user_distinguishes_adoption_delivery_and_verified_feedback_workbench(
    client, db
):
    issued, _, _ = finding.adopt(client)
    delivery = analysis.finding(client, issued)["deliveryRef"]
    source = proof.proof_source(client)
    contract = proof.put(
        client,
        f"deliveries/{delivery}/feedback",
        {"terms": proof.terms(source)},
        status=201,
    )
    use = proof.observation(contract, "use")
    (receipt, used), _ = proof.stage(client, source, [proof.observation(contract), use])
    proof.verify(client, receipt)
    proof.verify(client, used)
    effect = proof.observation(
        contract,
        "outcome",
        result="negative",
        useRef=used,
        windowStart=use["observedAt"],
        windowEnd=datetime.now(UTC).isoformat(),
    )
    (outcome,), _ = proof.stage(client, source, [effect])
    proof.verify(client, outcome)
    result = browser(
        db.settings, script="finding-value", issued=issued, delivery=delivery
    )
    assert result["observed"] == finding.value(client, issued, delivery)
    assert result["observed"]["outcome"] == "verified"
    assert result["another"]["outcome"] == "unknown"
    assert result["another"]["delivered"] == "verified"
    assert result["adoption"]["delivered"] == "unknown"
