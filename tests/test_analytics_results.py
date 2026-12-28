"""P6 从 P3 留存的确定端取值。重核当前资格，不以原计算替代已经停止的产物。"""

from suliu import storage
from suliu.computation import engine

from . import test_analytics as analysis
from . import test_governance as governance
from .permissions import grant
from .test_calculations import request_for
from .test_lineage import authorize, trace
from .test_materializations import later
from .test_retrieval import access, call
from .test_service import get

db = analysis.db
client = analysis.client


def result_input(ref):
    return {"role": "result", "ordinal": 0, "target": {"kind": "result", "ref": ref}}


def retain(client):
    binding = analysis.numeric_source(
        client, actions=[*analysis.OWNER, "evaluate", "retain"]
    )
    item, authority = analysis.batch(client, binding, 1, [10, 12, 14])
    evaluation = request_for(item["target"]["ref"], "x")
    evaluation["outputs"] = [{"key": "x", "mode": "reference", "expiresAt": later()}]
    answer = call(client, "evaluations", {"evaluation": evaluation})
    assert "deliveryRef" not in answer
    return answer["outputs"][0]["resultRef"], authority


def cannot_execute_again(*args, **kwargs):
    raise AssertionError("retained observations must never rerun the producer")


def test_analyze_result_replay_receipt_and_close(client, db, monkeypatch):
    ref, _ = retain(client)
    item = result_input(ref)
    with monkeypatch.context() as patch:
        patch.setattr(engine, "execute", cannot_execute_again)
        original = storage.open_read
        observed = []

        def read(tx, fixed, *args, **kwargs):
            assert isinstance(fixed, storage.ProducedSlice)
            observed.append(fixed.positions)
            return original(tx, fixed, *args, **kwargs)

        patch.setattr(storage, "open_read", read)
        result = analysis.analyze(
            client, item, measure="display", criterion=analysis.RULE
        )
        assert result["verdict"] == "supported" and result["result"]["mean"] == "12"
        assert result["resolvedInputs"] == [item] and observed == [(0, 1, 2)]
        assert (
            get(client, "deliveries/" + result["deliveryRef"])["providedMembers"] == 1
        )
        repeated = analysis.assess(client, result)
        assert (
            repeated["independence"] == "repeat"
            and repeated["result"] == result["result"]
        )
        issued = analysis.issue(client, [analysis.member(repeated)])
        assert analysis.finding(client, issued)["status"] == "active"
        with db.transaction() as tx:
            question = tx.execute(
                "SELECT model_revision,result_id FROM analytics.question"
            ).fetchone()
            assert question[0] is None and str(question[1]) == ref
            original_input = tx.execute(
                """SELECT result_id,input_scope->'readPositions',submission_id,content_id
                   FROM service.delivery_input WHERE delivery_id=%s""",
                (result["deliveryRef"],),
            ).fetchone()
            assert str(original_input[0]) == ref and original_input[1:] == (
                [0, 1, 2],
                None,
                None,
            )
        call(client, f"results/{ref}/closures", {"basis": "withdrawn"})
        analysis.analyze(client, item, measure="display", status=409)
        analysis.assess(client, repeated, status=409)
        analysis.finding(client, issued, status=409)


def test_result_second_reader_scoped_to_output_and_live_origin(client):
    ref, original = retain(client)
    grant(client, "domain", None, {"actions": ["analyze"]}, token="viewer")
    item = result_input(ref)
    query = {"inputs": [item], "method": "describe", "measure": ["display"]}
    call(client, "analyses", query, status=404, token="viewer")
    limit = access([["display"]]) | {"recipient": "viewer", "positions": [1, 2]}
    grant(client, "result", ref, limit, token="viewer")
    observed = call(client, "analyses", query, token="viewer")
    assert observed["result"]["mean"] == "13" and observed["counts"]["observed"] == 2
    assert "10" not in {observed["result"]["minimum"], observed["result"]["maximum"]}
    governance.change(client, original, None)
    call(client, "analyses", query, status=404, token="viewer")
    call(client, "analyses", query, status=404)


def test_equal_sized_reader_scope_change_does_not_shift_prior_result_positions(client):
    ref, _ = retain(client)
    grant(client, "domain", None, {"actions": ["analyze"]}, token="viewer")
    authorize(client)
    rights = access([["display"]]) | {"recipient": "viewer"}
    initial = grant(
        client, "result", ref, rights | {"positions": [1, 2]}, token="viewer"
    )
    query = {
        "inputs": [result_input(ref)],
        "method": "describe",
        "measure": ["display"],
        "criterion": analysis.RULE,
    }
    prior = call(client, "analyses", query, token="viewer")
    governance.change(client, initial["grant"], None)
    grant(client, "result", ref, rights | {"positions": [0, 1]}, token="viewer")
    call(
        client,
        f"claims/{prior['claimRef']}/assessments",
        {"previous": prior["assessmentRef"]},
        404,
        "viewer",
    )
    fresh = call(client, "analyses", query, token="viewer")
    assert prior["result"]["mean"] == "13" and fresh["result"]["mean"] == "11"
    assert prior["questionRef"] != fresh["questionRef"]
    for i, expected in enumerate(((fresh,), (prior, fresh), (prior,))):
        page = trace(client, ref, "result", {"position": i, "path": ["display"]})
        assert {r["deliveryRef"] for r in page["items"]} == {
            r["deliveryRef"] for r in expected
        }
    for version, positions in ((prior, [1, 2]), (fresh, [0, 1])):
        (record,) = trace(client, version["deliveryRef"], "delivery")["items"]
        (part,) = record["processingInputs"]
        assert part["positions"] == part["readPositions"] == positions


def test_retained_exclusive_alternative_cannot_be_opened_via_summary(client, db):
    grant(
        client,
        "domain",
        None,
        {"actions": ["register_computation", "retain", "analyze"]},
    )
    keys = ("left", "right")
    definition = {
        "nodes": [
            {"key": "p", "ports": [{"key": k, "expr": {"literal": k}} for k in keys]}
        ],
        "outputs": [{"key": k, "source": {"node": "p", "port": k}} for k in keys],
    }
    rev = call(
        client,
        "computations",
        {"namespace": "n", "shortKey": "pair", "definition": definition},
        201,
    )["revision"]
    grant(
        client,
        "calculation",
        rev,
        {
            "actions": ["call"],
            "exclusive": [
                {"output": k, "scopeKey": "side", "alternative": k} for k in keys
            ],
        },
    )
    saved = {}
    for k in keys:
        body = {
            "revision": rev,
            "outputs": [{"key": k, "mode": "reference", "expiresAt": later()}],
        }
        ref = call(client, "evaluations", {"evaluation": body})["outputs"][0][
            "resultRef"
        ]
        saved[k] = result_input(ref)
    left = analysis.analyze(client, saved["left"], "frequency", "left")
    assert left["result"]["frequencies"] == [{"value": "left", "count": 1}]
    analysis.analyze(client, saved["right"], "frequency", "right", status=403)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT alternative FROM service.disclosure_scope"
        ).fetchall() == [("left",)]
