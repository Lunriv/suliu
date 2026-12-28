"""长订阅的控制回执与分区明细分开，续查仍按原代次和实际证据核定。"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from suliu import feedback
from suliu import feedback_exchange as exchange
from suliu.api import receipt_check
from suliu.feedback_exchange_api import Inspect, Subscription

from . import test_feedback as f
from . import test_feedback_exchange as e
from . import test_governance as g
from .test_service import get, service_app

base_db = e.base_db
db = e.db
client = e.client


def test_complete_progress_fits_original_response_budget(settings):
    report = {
        "subscriptionRef": str(uuid4()),
        "baselineRef": str(uuid4()),
        "generation": 1,
        "status": "active",
        "partitions": [exchange._partition("dataset", 0, {}, 0, exchange.GAP_LIMIT)],
    }
    size = len(json.dumps(report, separators=(",", ":")).encode())
    state = SimpleNamespace(
        settings=settings.model_copy(update={"max_response_bytes": size})
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    confirmed = receipt_check(request, Subscription)(report)
    assert confirmed.model_dump(mode="json") == report


def test_interleaved_gaps_resume_without_moving_continuous_boundaries():
    verified = {0: {"L1"}, 1: {"L2"}, 2: {"L1", "L2"}, 5: {"L1"}}
    receipts, uses = [], []
    start = 0
    for expected in (3, 5, None):
        page = exchange._partition("p", 7, verified, start, 2)
        assert page["nextRead"] == 7
        assert page["nextReceipt"] == 1 and page["nextUse"] == 0
        assert page.get("nextGap") == expected
        receipts.extend(page["receiptGaps"])
        uses.extend(page["useGaps"])
        start = expected
    assert receipts == [1, 3, 4, 6]
    assert uses == [0, 3, 4, 5, 6]


@pytest.mark.parametrize(
    "args",
    [
        {"gapFrom": -1},
        {"gapFrom": 2, "generation": 1},
        {"gapFrom": 2, "partition": "p"},
        {"gapLimit": 0},
        {"gapLimit": exchange.GAP_LIMIT + 1},
    ],
)
def test_continuation_requires_explicit_scope_and_bounds(args):
    with pytest.raises(ValidationError):
        Inspect(domain="A", purpose="use", **args)


def _extend_history(db, batch):
    # 复用一次真实快照的交接结构，批量建立后续选择与实发，避免逐次发布数百次。
    with db.transaction() as tx:
        tx.execute(
            """CREATE TEMP TABLE copies ON COMMIT DROP AS
               SELECT n,gen_random_uuid() AS selection,gen_random_uuid() AS delivery,
                      gen_random_uuid() AS disclosure FROM generate_series(1,599) n"""
        )
        tx.execute(
            """INSERT INTO service.selection
                 (id,release_id,target_kind,target_id,purpose,recipient,scope_key,
                  number,previous_id,approval,effective_at,decision_id,evidence)
               SELECT c.selection,s.release_id,s.target_kind,s.target_id,s.purpose,
                      s.recipient,s.scope_key,s.number+c.n,lag(c.selection,1,s.id)
                      OVER (ORDER BY c.n),s.approval,s.effective_at,s.decision_id,s.evidence
               FROM service.selection s CROSS JOIN copies c WHERE s.id=%s""",
            (batch["selection"],),
        )
        tx.execute(
            """INSERT INTO governance.audit
                 (id,request_ref,identity_context,domain_key,purpose,action,target,grant_id,result,details)
               SELECT c.disclosure,a.request_ref,a.identity_context,a.domain_key,a.purpose,
                      a.action,a.target,a.grant_id,a.result,a.details
               FROM governance.audit a JOIN service.handoff h ON h.disclosure_id=a.id
               CROSS JOIN copies c WHERE h.id=%s""",
            (batch["deliveryRef"],),
        )
        tx.execute(
            """INSERT INTO service.handoff
                 (id,disclosure_id,recipient,purpose,query_basis,output_basis,selection_id)
               SELECT c.delivery,c.disclosure,h.recipient,h.purpose,h.query_basis,h.output_basis,c.selection
               FROM service.handoff h CROSS JOIN copies c WHERE h.id=%s""",
            (batch["deliveryRef"],),
        )
        tx.execute(
            "INSERT INTO service.delivery(id,body_bytes) SELECT delivery,1 FROM copies"
        )
        tx.execute(
            """INSERT INTO service.subscription_batch
                 (delivery_id,subscription_id,generation,partition_key)
               SELECT delivery,%s,1,'dataset' FROM copies""",
            (batch["subscriptionRef"],),
        )


def test_long_history_does_not_block_control_or_late_feedback(client, db, monkeypatch):
    _, target, _, _, first, proofs, _ = e.prepare(client, db)
    sub = f.put(
        client,
        "subscriptions",
        {
            "plan": e.plan(client, target),
            "endsAt": (datetime.now(UTC) + timedelta(minutes=20)).isoformat(),
            "mode": "replace",
        },
        token="owner",
        status=201,
    )
    path = "subscriptions/" + sub["subscriptionRef"]
    batch = e.snapshot(client, path, first["selection"])
    _extend_history(db, batch)
    settings = db.settings.model_copy(update={"max_response_bytes": 4096})
    with g.TestClient(service_app(settings)) as api:
        (page,) = get(api, path, token="owner")["partitions"]
        assert page["nextRead"] == 600 and page["nextReceipt"] == page["nextUse"] == 0
        assert page["receiptGaps"] == page["useGaps"] == list(range(exchange.GAP_LIMIT))
        assert page["nextGap"] == exchange.GAP_LIMIT
        assert "feedback" not in get(
            api, "deliveries/" + batch["deliveryRef"], token="owner"
        )
        get(api, path, token="owner", gapFrom=page["nextGap"], status=422)
        get(api, path, token="owner", generation=1, partition="other", status=404)
        with monkeypatch.context() as patch:
            patch.setattr(
                exchange, "_positions", lambda *a, **kw: pytest.fail("控制不读取历史")
            )
            for action, status in (("pause", "paused"), ("end", "ended")):
                result = e.call(
                    api, path + "/changes", generation=1, action=action, basis="stop"
                )
                assert result["status"] == status and result["partitions"] == []

        # 未约定回传时没有待办，事后补登的原交付仍能核证。
        f.put(
            api,
            "deliveries/" + batch["deliveryRef"] + "/feedback",
            {"terms": f.terms(proofs, "L1")},
            token="owner",
            status=201,
        )
        material = e.proof(api, proofs, batch)
        acknowledged = e.call(
            api, path + "/receipts", materialRef=material, basis="late"
        )
        assert acknowledged["status"] == "ended"
        (page,) = acknowledged["partitions"]
        assert page["nextReceipt"] == 1 and page["nextUse"] == 0
        assert page["receiptGaps"] == list(range(1, exchange.GAP_LIMIT))
        assert page["useGaps"] == list(range(exchange.GAP_LIMIT))
        (last,) = get(
            api,
            path,
            token="owner",
            generation=1,
            partition="dataset",
            gapFrom=598,
            gapLimit=2,
        )["partitions"]
        assert "nextGap" not in last
        assert last["receiptGaps"] == last["useGaps"] == [598, 599]
        assert last["nextReceipt"] == 1 and last["nextUse"] == 0

    # 响应仅够放下状态时，确认材料仍提交，可沿原代次核对。
    use = e.proof(client, proofs, batch, "use")
    with g.TestClient(
        service_app(settings.model_copy(update={"max_response_bytes": 240}))
    ) as tiny:
        result = e.call(tiny, path + "/receipts", materialRef=use, basis="late")
        assert result["generation"] == 1 and result["partitions"] == []
    assert get(client, path, token="owner")["partitions"][0]["nextUse"] == 1


def test_material_eligibility_batches_reads_but_checks_each_position_and_original_grant(
    client, db
):
    _, _, _, _, first, source, path = e.prepare(client, db)
    sent = e.snapshot(client, path, first["selection"])
    receipt = e.batch_observation(client, sent)
    delivery = UUID(sent["deliveryRef"])

    def eligible():
        with db.transaction() as tx:
            before = db.statements
            refs = feedback._eligible(tx, g.ctx("owner"), [delivery])
            return set(map(str, refs)), db.statements - before

    refs, grant = f.stage(client, source, [receipt] * 4, token="owner")
    f.verify(client, refs[0], token="owner")
    single, count = eligible()
    assert single == {refs[0]}
    for ref in refs[1:]:
        f.verify(client, ref, token="owner")
    other = e.proof(client, source, sent, "use")
    f.verify(client, other, token="owner")
    assert eligible() == (set(refs) | {other}, count)
    with db.transaction() as tx:
        submission = tx.execute(
            "SELECT submission_id FROM ingestion.material WHERE id=%s", (refs[1],)
        ).fetchone()[0]
        g.record_restriction(
            tx, g.ctx("owner"), submission, position=1, basis="withdrawn"
        )
    assert eligible() == (set(refs) - {refs[1]} | {other}, count)
    g.change(client, grant, {"read": f._PATHS, "project": f._PATHS, "positions": [2]})
    assert eligible() == ({other}, count)


def test_subscription_gap_pages_workbench(client, db):
    from .test_calculation_browser import browser

    _, _, _, _, first, _, path = e.prepare(client, db)
    batch = e.snapshot(client, path, first["selection"])
    _extend_history(db, batch)
    data = browser(db.settings, script="subscription-gaps", token="owner", path=path)
    assert data["second"] == get(
        client,
        path,
        token="owner",
        generation=1,
        partition="dataset",
        gapFrom=exchange.GAP_LIMIT,
    )
