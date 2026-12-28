"""本地建议只能解释获准的已有候选，不能改写验证、签发、成本或范围。"""

import pytest

from suliu.analysis.exploration import Adviser

from . import test_analytics as a
from . import test_governance as governance
from .test_analytics_exploration import ACTIONS, budget, explore
from .test_retrieval import call
from .test_service import get

db = a.db
client = a.client


@pytest.mark.parametrize("mode", ["disabled", "accepted", "unfounded", "low", "error"])
def test_local_explanation_cannot_change_deterministic_measurement_or_validation(
    client, db, mode
):
    binding = a.numeric_source(client, actions=ACTIONS)
    item, _ = a.batch(client, binding, 1, [1, 2, 2, 10, 11])
    check, _ = a.batch(client, binding, 6, [3, 4, 5])
    invoked = []

    def suggest(kinds):
        invoked.append(kinds)
        if mode == "error":
            raise ValueError("provider unavailable")
        result = {"index": 0, "alternative": "population_mix", "confidence": 0.9}
        if mode == "unfounded":
            result.update(mean="9999", threshold="42", publish=True, paths=[["hidden"]])
        if mode == "low":
            result["confidence"] = 0.89
        return result

    if mode != "disabled":
        client.app.state.exploration_adviser = Adviser(suggest, minimum_confidence=0.9)
    assert explore(client, item, confirmation=check)["reason"] == "budget_missing"
    assert invoked == []
    credits = budget(client, "observations", 8)
    runs = budget(client, "evaluations", 2)
    response = explore(client, item, confirmation=check)
    assert invoked == ([] if mode == "disabled" else [("measure",)])
    assert response["cost"] == {"observations": 8, "evaluations": 2}
    assert response["reason"] == "independent_check_complete"
    assert response["validation"]["criterion"]["threshold"] == "2"
    assert response["validation"]["independentWindows"] == 1
    (candidate,) = response["result"]
    assert candidate["mean"] == "5.2" and candidate["withoutExtreme"] == "3.75"
    if mode == "accepted":
        assert candidate["suggestion"] == {
            "status": "unverified",
            "alternative": "population_mix",
        }
    else:
        assert "suggestion" not in candidate
    assert "9999" not in str(response) and "confidence" not in str(response)
    repeated = explore(client, item, confirmation=check)
    assert repeated["reason"] == "no_new_evidence"
    assert invoked == ([] if mode == "disabled" else [("measure",)])
    assert get(client, "budgets/" + credits)["settled"] == "8"
    assert get(client, "budgets/" + runs)["settled"] == "2"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM analytics.finding").fetchone() == (0,)
        retained, handoff = tx.execute(
            """SELECT e.observations->'candidates', h.query_basis#>'{basis,outputs}'
            FROM analytics.exploration e JOIN service.handoff h
              ON e.id=(h.query_basis#>>'{basis,explorationRef}')::uuid
            WHERE h.id=%s""",
            (response["deliveryRef"],),
        ).fetchone()
        assert retained == handoff and ("suggestion" in retained[0]) == (
            mode == "accepted"
        )
        assert "9999" not in str(retained)


def test_callback_cannot_launch_reads_after_revocation_or_override_budget(client):
    binding = a.numeric_source(client, actions=ACTIONS)
    item, permission = a.batch(client, binding, 1, [1, 2, 3])
    credits = budget(client, "observations", 3)
    runs = budget(client, "evaluations", 1)
    invoked = []

    def advise(kinds):
        invoked.append(kinds)
        governance.change(client, permission, None)
        return {"index": 0, "alternative": "selection_change", "confidence": 1.0}

    client.app.state.exploration_adviser = Adviser(advise, minimum_confidence=0.8)
    call(client, "explorations", {"inputs": [item]}, 404)
    assert invoked == [("measure",)]
    assert get(client, "budgets/" + credits)["settled"] == "0"
    assert get(client, "budgets/" + runs)["settled"] == "0"


def test_explanation_checks_threshold_and_exact_response_shape():
    valid = {"index": 0, "alternative": "population_mix", "confidence": 0.9}
    with pytest.raises(ValueError):
        Adviser(lambda _: valid, minimum_confidence=0)
    for invalid in (
        {"index": 1},
        {"index": -1},
        {"index": True},
        {"confidence": float("nan")},
        {"confidence": True},
        {"alternative": "unsupported"},
        {"location": "hidden"},
    ):
        adviser = Adviser(lambda _, patch=invalid: valid | patch, 0.8)
        assert adviser.select(("category",)) is None
