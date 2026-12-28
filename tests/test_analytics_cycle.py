"""P3 留存端经 P6 正式判断再回 P3，仅对此判断重算，不为上游新增运行。"""

from uuid import UUID

import pytest

from suliu import storage
from suliu.computation import engine
from suliu.service import delivery

from . import test_analytics as a
from . import test_governance as governance
from . import test_runtime as runtime
from .permissions import grant
from .test_analytics_calculation import calculation, target
from .test_analytics_dispatch import change_before_send
from .test_analytics_production import retained
from .test_analytics_results import result_input
from .test_calculations import request_for
from .test_lineage import authorize, trace
from .test_retrieval import access, call

db = a.db
client = a.client


def cycle(client):
    binding = a.numeric_source(client, actions=[*a.OWNER, *runtime.RIGHTS])
    item, right = a.batch(client, binding, 1, [6, 9, 12])
    source = item["target"]["ref"]
    saved = retained(client, request_for(source, "x"), "x")
    claim = a.analyze(client, result_input(saved), measure="display", criterion=a.RULE)
    issued = a.issue(client, [a.member(claim)])
    return source, right, saved, claim, issued


def test_only_the_single_judgment_is_computed_and_actual_history_stays_queryable(
    client, db, monkeypatch
):
    src, _, ref, claim, approved = cycle(client)
    authorize(client)
    address = target(approved, claim)
    body = calculation(address, "observed", "value")
    reads = []
    evaluations = []
    real_read = storage.open_read
    real_execute = engine.execute

    def read(tx, fixed, *args, **kwargs):
        reads.append((type(fixed), tuple(fixed.positions)))
        return real_read(tx, fixed, *args, **kwargs)

    def compute(bound, inputs, *args, **kwargs):
        evaluations.append(
            [
                (layout.actual.grain, len(inputs[key]))
                for key, layout in bound.inputs.items()
            ]
        )
        return real_execute(bound, inputs, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "open_read", read)
        patch.setattr(engine, "execute", compute)
        answer = call(client, "evaluations", body)
    assert reads == [(storage.ProducedSlice, (0, 1, 2))]
    assert evaluations == [[("assessment", 1)]]
    (shown,) = answer["outputs"]
    assert shown["rows"] == [{"observed": "3", "value": "9"}]
    assert src not in str(answer) and ref not in str(answer)
    receipt = answer["deliveryRef"]
    (history,) = trace(client, receipt, "delivery")["items"]
    (input_fact,) = history["processingInputs"]
    assert input_fact["result"] == ref and input_fact["readPositions"] == [0, 1, 2]
    assert history["query"]["method"] == "finding_calculation"
    assert history["query"]["assessmentRef"] == claim["assessmentRef"]
    assert (
        history["query"]["nature"] == "assessment"
        and history["query"]["newObservation"] is False
    )
    source_use = trace(client, src, scope={"path": ["x"], "position": 2})
    assert receipt in {e["deliveryRef"] for e in source_use["items"]}
    assert trace(client, src, scope={"path": ["id"]})["matched"] == 0
    with db.transaction() as tx:
        assert tx.execute("""SELECT (SELECT count(*) FROM computation.result),
            (SELECT count(*) FROM computation.production),
            (SELECT count(*) FROM analytics.assessment),
            (SELECT count(*) FROM runtime.run), (SELECT count(*) FROM runtime.meter)
        """).fetchone() == (1, 1, 1, 0, 0)
        # 只推进本条产物的有效期边界，不用墙钟等待。
        tx.execute(
            "UPDATE computation.result SET expires_at=clock_timestamp() WHERE ref=%s",
            (ref,),
        )
    assert "outputs" not in call(client, "evaluations", body, 409)
    assert trace(client, receipt, "delivery")["items"] == [history]


def test_viewer_cannot_substitute_a_narrower_slice_or_another_identity(client):
    source, right, ref, claim, approved = cycle(client)
    grant(client, "domain", None, {"actions": ["analyze", "evaluate"]}, token="viewer")
    body = calculation(target(approved, claim), "value")
    call(client, "evaluations", body, 404, "viewer")
    terms = access([["display"]]) | {"recipient": "viewer"}
    permit = grant(client, "result", ref, terms | {"positions": [1, 2]}, token="viewer")
    call(client, "evaluations", body, 404, "viewer")
    governance.change(client, permit["grant"], None)
    grant(client, "result", ref, terms, token="viewer")
    allowed = call(client, "evaluations", body, token="viewer")
    assert allowed["outputs"][0]["rows"] == [{"value": "9"}]
    assert source not in str(allowed) and ref not in str(allowed)
    trace(
        client,
        allowed["deliveryRef"],
        "delivery",
        status=404,
        token="viewer",
        ctx={"domain": "A", "purpose": "use"},
    )
    governance.change(client, right, None)
    call(client, "evaluations", body, 404, "viewer")
    call(client, "evaluations", body, 404)


def test_real_task_run_delivery_and_result_ids_cannot_stand_for_a_claim_or_input(
    client,
):
    _, _, ref, claim, approved = cycle(client)
    task = runtime.submit(client, runtime.scheduled("value"))
    address = target(approved, claim)
    for wrong in (task["taskRef"], task["runRef"], claim["deliveryRef"]):
        call(client, "evaluations", calculation(address | {"ref": wrong}), 404)
        a.analyze(client, result_input(wrong), measure="display", status=404)
    call(client, "evaluations", calculation(address | {"ref": ref}), 404)
    invalid_work = runtime.scheduled("value", key="finding-attempt") | calculation(
        address
    )
    call(client, "tasks", invalid_work, 422)


@pytest.mark.parametrize("mode", ["close", "origin"])
def test_send_rechecks_result_and_ancestry(client, db, monkeypatch, mode):
    _, authority, saved, claim, issued = cycle(client)
    body = calculation(target(issued, claim))

    def interrupt(api):
        if mode == "close":
            call(api, f"results/{saved}/closures", {"basis": "withdrawn"})
        else:
            governance.change(api, authority, None)

    with change_before_send(monkeypatch, db, interrupt):
        assert "outputs" not in call(client, "evaluations", body, 404)


def test_release_coordinates_with_issuance_and_challenge(client, db, monkeypatch):
    _, _, _, claim, approved = cycle(client)
    original = delivery.release_body
    checked = []

    def coordinated(tx, ref):
        with db.transaction() as other:
            for table, identifier in (
                ("finding", approved["findingRef"]),
                ("claim", claim["claimRef"]),
            ):
                available = other.execute(
                    f"SELECT id FROM analytics.{table} WHERE id=%s FOR UPDATE SKIP LOCKED",
                    (UUID(identifier),),
                ).fetchone()
                checked.append((table, available))
        return original(tx, ref)

    with monkeypatch.context() as patch:
        patch.setattr(delivery, "release_body", coordinated)
        call(client, "evaluations", calculation(target(approved, claim)))
    assert checked == [("finding", None), ("claim", None)]
