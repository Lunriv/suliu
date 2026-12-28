"""连续交换仅从已证的正式选择与同代实发推进，不采信调用者自报位置。"""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from suliu import supply
from suliu.api import create_app
from suliu.service_api import service_routes

from . import test_adoption as adoption
from . import test_feedback as f
from . import test_governance as g
from . import test_lineage as lineage
from . import test_releases as releases
from . import test_service_targets as targets
from . import test_supply as s
from . import test_supply_stop as stop
from . import test_virtual as virtual
from .test_calculations import post
from .test_service import get, query, service_app

base_db = s.base_db
db = s.db
client = g.client


def plan(api, x, kind="dataset"):
    body = s.request(api, x, kind)
    return {"inputs": body["inputs"], "projection": body["projection"]}


def call(api, path, **body):
    return f.put(api, path, body, token="owner")


def target_grant(db, ref):
    with db.transaction() as tx:
        return str(
            tx.execute(
                """SELECT id FROM governance.grant_record WHERE subject='owner'
               AND dataset_id=%s AND closed_at IS NULL""",
                (ref,),
            ).fetchone()[0]
        )


def prepare(api, db):
    source, _, x, base, one, _ = s.setup(api, db)
    first = s.publish(api, x, one["content"])
    g.grant(
        api,
        "domain",
        None,
        {"actions": ["subscribe", "submit_feedback", "review_feedback"]},
        token="owner",
    )
    proofs = f.proof_source(api)
    body = {
        "plan": plan(api, x),
        "endsAt": (datetime.now(UTC) + timedelta(minutes=20)).isoformat(),
        "terms": f.terms(proofs, "L2"),
        "mode": "replace",
    }
    result = f.put(api, "subscriptions", body, token="owner", status=201)
    assert result["baselineRef"] == first["selection"]
    assert result["partitions"][0]["nextRead"] == 0
    return (
        source,
        x,
        base,
        one,
        first,
        proofs,
        "subscriptions/" + result["subscriptionRef"],
    )


def snapshot(api, path, baseline, generation=1, status=200, partition="dataset"):
    return f.put(
        api,
        "deliveries",
        {
            "kind": "subscription",
            "subscriptionRef": path.rsplit("/", 1)[1],
            "generation": generation,
            "partition": partition,
            "baselineRef": baseline,
        },
        token="owner",
        status=status,
    )


def pull(api, path, position, generation=1, status=200, partition="dataset"):
    return f.put(
        api,
        path + "/batches",
        {"generation": generation, "partition": partition, "position": position},
        token="owner",
        status=status,
    )


def batch_observation(api, batch, kind="receipt", *, start=0, end=None):
    issued = get(api, "deliveries/" + batch["deliveryRef"], token="owner")
    return f.observation(
        {
            "deliveryRef": batch["deliveryRef"],
            "versions": [batch["selection"]],
            "members": len(batch["output"]["result"]),
        },
        kind,
        recipient="owner",
        start=start,
        end=end,
        observedAt=issued["confirmedAt"],
    )


def proof(api, source, batch, kind="receipt"):
    material = batch_observation(api, batch, kind)
    (ref,), _ = f.stage(api, source, [material], token="owner")
    return ref


@pytest.mark.parametrize(
    ("files", "operation"), [(False, "takeResult"), (True, "downloadFile")]
)
def test_discover_snapshot_on_delivery_route_with_or_without_file_exchange(
    client, db, files, operation
):
    *_, first, _, path = prepare(client, db)
    pull(client, path, 0, status=422)
    app = create_app(
        db.settings, authenticate=g.identify, routes=[service_routes(files=files)]
    )
    with g.TestClient(app) as api:
        (offer,) = get(api, "capabilities", token="owner", operation="subscribe")[
            "operations"
        ]
        assert {"operationId": operation} in offer["bindings"]
        assert offer["constraints"] == {
            "snapshotKind": "subscription",
            "firstChange": 1,
        }
        spec = api.get("/openapi.json").json()
        route = spec["paths"]["/api/v1/deliveries"]["post"]
        assert route["operationId"] == operation
        schema = route["requestBody"]["content"]["application/json"]["schema"]
        choices = [
            spec["components"]["schemas"][ref["$ref"].split("/")[-1]]
            for ref in schema["anyOf"]
        ]
        (binding,) = [
            choice
            for choice in choices
            if choice["properties"].get("kind", {}).get("const") == "subscription"
        ]
        assert {
            "kind",
            "baselineRef",
            "subscriptionRef",
            "generation",
            "partition",
        } <= set(binding["required"])
        assert (
            snapshot(api, path, str(uuid4()), status=409)["reason"]
            == "baseline_conflict"
        )
        with db.transaction() as tx:
            assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
        batch = snapshot(api, path, first["selection"])
        assert batch["baselineRef"] == batch["selection"] == first["selection"]
        assert (
            batch["recipient"] == "owner"
            and batch["position"] == 0
            and batch["nextPosition"] == 1
        )
        assert (
            get(api, "deliveries/" + batch["deliveryRef"], token="owner")["observation"]
            == "complete"
        )


def test_real_batch_partial_receipts_delayed_use_and_old_generation(client, db):
    source, x, base, one, first, proofs, path = prepare(client, db)
    initial = snapshot(client, path, first["selection"])
    assert initial["change"] == "snapshot"
    assert initial["output"]["result"] == [{"x0": "a"}, {"x0": "b"}]
    old = proof(client, proofs, initial)
    old_use = proof(client, proofs, initial, "use")
    read = get(client, path, token="owner")["partitions"][0]
    assert read["nextRead"] == 1 and read["nextReceipt"] == read["nextUse"] == 0
    second = releases.adopt(client, source, x, base, "cc", one["selection"])
    s.allow(client, second["source"], x)
    selected = s.publish(client, x, second["content"], first["selection"])
    batch = pull(client, path, 1)
    assert batch["selection"] == selected["selection"]
    assert batch["recipient"] == "owner" and batch["baselineRef"] == first["selection"]
    assert (
        batch["change"] == "replace" and batch["output"]["result"] == [{"x0": "c"}] * 2
    )
    material = proof(client, proofs, batch)
    f.put(
        client,
        path + "/receipts",
        {"materialRef": material, "basis": "checked", "position": 2},
        status=422,
        token="owner",
    )
    late = call(client, path + "/receipts", materialRef=material, basis="checked")
    assert late["partitions"][0] == {
        "partition": "dataset",
        "firstChange": 1,
        "nextRead": 2,
        "nextReceipt": 0,
        "nextUse": 0,
        "receiptGaps": [0],
        "useGaps": [0, 1],
    }
    assert (
        call(client, path + "/receipts", materialRef=old, basis="checked")[
            "partitions"
        ][0]["nextReceipt"]
        == 2
    )
    rebased = call(
        client,
        path + "/changes",
        generation=1,
        action="rebase",
        plan=plan(client, x),
        basis="refresh",
    )
    assert rebased["generation"] == 2
    assert pull(client, path, 1, status=409)["reason"] == "generation_conflict"
    old_status = call(client, path + "/receipts", materialRef=old_use, basis="late")
    assert old_status["generation"] == 1 and old_status["partitions"][0]["nextUse"] == 1
    assert get(client, path, token="owner", generation=1) == old_status
    assert get(client, path, token="owner") == rebased
    assert (
        snapshot(client, path, first["selection"], status=409)["reason"]
        == "generation_conflict"
    )
    assert (
        snapshot(client, path, rebased["baselineRef"], generation=2)["change"]
        == "snapshot"
    )
    stop.stop(client, selected["manifest"]["release"], selected["selection"])
    assert (
        pull(client, path, 1, generation=2, status=409)["reason"] == "rebase_required"
    )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (3,)


def dynamic_input(client, db):
    binding, model, request, target, _, _ = virtual.start(client, db)
    physical = deepcopy(request)
    physical["outputs"] = [{"key": "port", "mode": "adopt", "adopt": target}]
    (first,) = post(client, "evaluations", {"evaluation": physical})["outputs"]
    target["previous"] = first["selection"]
    dataset, options = adoption.create(client, model, key="live")
    rule = {"dataset": dataset, "requirement": options["requirement"], "previous": None}
    virtual.authorize(client, db, rule, publish=True)
    g.grant(client, "domain", None, {"actions": ["subscribe"]}, token="owner")
    request["inputs"][0]["target"] = {"kind": "dataset", "ref": target["dataset"]}
    return model, request, rule, binding, physical


def test_subscription_position_cannot_follow_dynamic_virtual_inputs(client, db):
    model, request, rule, binding, physical = dynamic_input(client, db)
    dataset = rule["dataset"]
    s.consumer(client, dataset, model)
    content = virtual.choose(client, rule, request)["content"]
    bundle = releases.prepare(client, dataset, content, supply=s.WINDOW, virtual=True)
    selected = releases.choose(client, bundle["manifest"]["release"])
    body = {
        "plan": plan(client, dataset),
        "endsAt": (datetime.now(UTC) + timedelta(minutes=20)).isoformat(),
        "mode": "replace",
    }
    denied = f.put(client, "subscriptions", body, token="owner", status=409)
    assert denied["reason"] == "fixed_content_required"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.subscription").fetchone() == (
            0,
        )
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)

    # 同一正式选择可在普通查询中交付两个不同结果，不能共用一个订阅位置。
    ordinary = s.request(client, dataset)
    before = query(client, ordinary, token="owner")
    assert before["outputs"][0]["result"] == [{"x0": "u"}, {"x0": "z"}]
    upstream = request["inputs"][0]["target"]["ref"]
    changed, _ = virtual.source(client, binding, upstream, ("two", "three"))
    physical["inputs"][0]["target"]["ref"] = changed
    post(client, "evaluations", {"evaluation": physical})
    after = query(client, ordinary, token="owner")
    assert after["outputs"][0]["result"] == [{"x0": "two"}, {"x0": "three"}]
    event = get(client, "notifications", token="owner", kind="dataset", target=dataset)
    assert event["eventId"] == selected["selection"]


def test_virtual_successor_only_stops_its_subscription_partition(client, db):
    model, request, rule, _, _ = dynamic_input(client, db)
    dataset = rule["dataset"]
    output = {"key": "port", "mode": "adopt", "adopt": rule}
    physical = request | {"outputs": [output]}
    (fixed,) = post(client, "evaluations", {"evaluation": physical})["outputs"]
    targets.grant(client, "domain", None, "register_asset")
    targets.grant(client, "dataset", dataset, "bind_asset")
    asset = targets.call(
        client,
        "assets",
        assetKey="pair",
        composition=targets.composition(dataset, dataset),
    )["asset"]
    ports = ("one", "two")
    s.permit(client, asset, "asset")
    s.consumer(client, asset, model, "asset", ports)
    first = s.publish(client, asset, fixed["content"], kind="asset", ports=ports)
    body = {
        "plan": plan(client, asset, "asset"),
        "endsAt": (datetime.now(UTC) + timedelta(minutes=20)).isoformat(),
        "mode": "replace",
    }
    sub = f.put(client, "subscriptions", body, token="owner", status=201)
    path = "subscriptions/" + sub["subscriptionRef"]
    for port in ports:
        snapshot(client, path, first["selection"], partition=port)

    rule["previous"] = fixed["selection"]
    live = virtual.choose(client, rule, request)
    bundle = releases.prepare(
        client,
        asset,
        None,
        first["selection"],
        target={"kind": "asset", "ref": asset, "version": 1},
        supply=s.WINDOW,
        items=[
            {"port": "one", "content": fixed["content"]},
            {"port": "two", "content": live["content"], "virtual": True},
        ],
    )
    switched = releases.choose(
        client, bundle["manifest"]["release"], first["selection"]
    )
    blocked = pull(client, path, 1, partition="two", status=409)
    assert blocked["reason"] == "rebase_required"
    assert pull(client, path, 1, partition="one")["selection"] == switched["selection"]
    mixed = plan(client, asset, "asset")
    denied = f.put(
        client,
        path + "/changes",
        {"generation": 1, "action": "rebase", "basis": "refresh", "plan": mixed},
        token="owner",
        status=409,
    )
    assert denied["reason"] == "fixed_content_required"
    current = get(client, path, token="owner")
    assert current["generation"] == 1
    assert {p["partition"]: p["nextRead"] for p in current["partitions"]} == {
        "one": 2,
        "two": 1,
    }
    assert mixed["inputs"][0]["port"] == "one"
    body["plan"] = {key: values[:1] for key, values in mixed.items()}
    fixed_only = f.put(client, "subscriptions", body, token="owner", status=201)
    assert [p["partition"] for p in fixed_only["partitions"]] == ["one"]


def test_skip_missing_base_notifications_pause_and_end(client, db):
    source, x, base, one, first, _, path = prepare(client, db)
    candidate = releases.adopt(client, source, x, base, "d", one["selection"])
    s.allow(client, candidate["source"], x)
    selected = s.publish(client, x, candidate["content"], first["selection"])
    assert (
        snapshot(client, path, first["selection"], status=409)["reason"]
        == "rebase_required"
    )
    assert pull(client, path, 1, status=409)["reason"] == "rebase_required"
    event = get(client, "notifications", token="owner", kind="dataset", target=x)
    assert event["eventId"] == selected["selection"] and event["acknowledgedAt"] is None
    ack = "notifications/" + event["eventId"] + "/acknowledgements"
    result = call(client, ack, target=event["target"], basis="seen")
    assert (
        result["acknowledgedAt"]
        and call(client, ack, target=event["target"], basis="seen") == result
    )
    assert get(client, path, token="owner")["partitions"][0]["nextRead"] == 0
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.notification_ack"
        ).fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
    call(client, path + "/changes", generation=1, action="pause", basis="maintenance")
    assert (
        snapshot(client, path, first["selection"], status=409)["reason"]
        == "subscription_paused"
    )
    call(client, path + "/changes", generation=1, action="resume", basis="resumed")
    call(client, path + "/changes", generation=1, action="end", basis="closed")
    assert (
        snapshot(client, path, first["selection"], status=409)["reason"]
        == "subscription_ended"
    )


def test_same_transaction_journal_failure_leaves_no_handoff(client, db):
    _, x, _, _, _, _, _ = prepare(client, db)
    body = plan(client, x)
    slots = tuple(map(supply.SupplyInput.model_validate, body["inputs"]))
    fields = tuple(map(supply.Projection.model_validate, body["projection"]))

    def interrupt(tx, ref):
        assert isinstance(ref, UUID)
        assert tx.execute(
            "SELECT id FROM service.handoff WHERE id=%s", (ref,)
        ).fetchone()
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        supply.deliver(
            db, g.ctx("owner"), slots, fields, lambda *_: None, journal=interrupt
        )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)


@pytest.mark.parametrize("right", ["verify_delivery", "review_feedback"])
def test_subscription_rechecks_agreed_rights_while_plain_supply_is_still_permitted(
    client, db, right
):
    _, x, base, _, first, _, path = prepare(client, db)
    if right == "verify_delivery":
        g.change(
            client,
            target_grant(db, x),
            {
                "recipient": "owner",
                "actions": ["query_supply"],
                "supply": [
                    {
                        "scopeKey": "main",
                        "port": "dataset",
                        "revision": base["modelRevision"],
                        "fields": [["v"]],
                    }
                ],
            },
        )
    else:
        with db.transaction() as tx:
            grant = tx.execute("""SELECT id FROM governance.grant_record WHERE subject='owner'
                AND permissions->'actions' ? 'review_feedback' AND closed_at IS NULL""").fetchone()[
                0
            ]
        g.change(client, str(grant), {"actions": ["subscribe", "submit_feedback"]})
    plain = s.query(client, s.request(client, x), token="owner")
    assert plain["deliveryRef"]
    snapshot(client, path, first["selection"], status=404)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (1,)
        assert tx.execute(
            "SELECT count(*) FROM service.subscription_batch"
        ).fetchone() == (0,)
        assert tx.execute(
            "SELECT count(*) FROM service.feedback_contract"
        ).fetchone() == (0,)


def test_repeated_batches_keep_separate_evidence_and_current_access(client, db):
    _, x, _, _, first, source, path = prepare(client, db)
    initial = snapshot(client, path, first["selection"])
    retry = snapshot(client, path, first["selection"])
    assert initial["deliveryRef"] != retry["deliveryRef"]

    def receipt(batch, start):
        return batch_observation(client, batch, start=start, end=start + 1)

    (partial, other), _ = f.stage(
        client, source, [receipt(initial, 0), receipt(retry, 1)], token="owner"
    )
    for ref in (partial, other):
        state = call(client, path + "/receipts", materialRef=ref, basis="part")
        assert state["partitions"][0]["nextRead"] == 1
        assert state["partitions"][0]["nextReceipt"] == 0
    (complete,), grant = f.stage(client, source, [receipt(initial, 1)], token="owner")
    f.verify(client, complete, token="owner")
    acknowledged = call(
        client, path + "/receipts", materialRef=complete, basis="confirmed"
    )
    assert acknowledged["partitions"][0]["nextReceipt"] == 1
    assert (
        call(client, path + "/receipts", materialRef=complete, basis="retry")
        == acknowledged
    )
    g.change(client, grant, None)
    assert get(client, path, token="owner")["partitions"][0]["nextReceipt"] == 0
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.receipt").fetchone() == (3,)
        assert (
            tx.execute("""SELECT DISTINCT a.action FROM service.feedback_contract c
                             JOIN governance.audit a ON a.id=c.decision_id""").fetchall()
            == [("review_feedback",)]
        )
    g.change(client, target_grant(db, x), None)
    get(client, path, token="owner", status=404)
    # 撤权后无论请求已知位置还是尚未发生的位置，都不能推断当前供应是否有变化。
    snapshot(client, path, first["selection"], status=404)
    pull(client, path, 1, status=404)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.subscription_batch"
        ).fetchone() == (2,)
    stopped = call(
        client, path + "/changes", generation=1, action="end", basis="revoked"
    )
    assert stopped["status"] == "ended" and not stopped["partitions"]


@pytest.mark.parametrize("headers_sent", [False, True])
def test_pause_between_preparation_and_send_never_advances_the_position(
    client, db, monkeypatch, headers_sent
):
    *_, first, proofs, path = prepare(client, db)
    original = JSONResponse.__call__
    refs = []

    async def suspend(self, scope, receive, send):
        ref = self.headers.get("X-Delivery-Ref")
        if not ref:
            return await original(self, scope, receive, send)
        refs.append(ref)
        if headers_sent:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": self.raw_headers,
                }
            )
        await run_in_threadpool(
            call, other, path + "/changes", generation=1, action="pause", basis="stop"
        )
        if headers_sent:
            return await send({"type": "http.response.body", "body": self.body})
        await original(self, scope, receive, send)

    with (
        g.TestClient(service_app(db.settings)) as other,
        monkeypatch.context() as patch,
    ):
        patch.setattr(JSONResponse, "__call__", suspend)
        if headers_sent:
            with pytest.raises(ConnectionError, match="delivery stopped"):
                snapshot(client, path, first["selection"])
        else:
            snapshot(client, path, first["selection"], status=404)
    assert len(refs) == 1
    detail = get(client, "deliveries/" + refs[0], token="owner")
    assert detail["observation"] == ("headers_only" if headers_sent else "not_started")
    assert not detail["feedback"]["verified"]
    assert get(client, path, token="owner")["partitions"][0]["nextRead"] == 0
    forged = f.observation(
        {"deliveryRef": refs[0], "versions": [detail["supplySelection"]], "members": 2},
        recipient="owner",
    )
    (material,), _ = f.stage(client, proofs, [forged], token="owner")
    error = f.put(
        client,
        path + "/receipts",
        {"materialRef": material, "basis": "claimed"},
        token="owner",
        status=409,
    )
    assert error["reason"] == "delivery_unconfirmed"
    call(
        client, path + "/changes", generation=1, action="resume", basis="now permitted"
    )
    assert snapshot(client, path, first["selection"])["deliveryRef"] != refs[0]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.subscription_batch"
        ).fetchone() == (2,)
        assert tx.execute(
            "SELECT count(*) FROM service.exchange_progress"
        ).fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.receipt").fetchone() == (0,)


def test_revoke_after_notification_lookup_prevents_acknowledgement(
    client, db, monkeypatch
):
    _, x, _, _, _, _, _ = prepare(client, db)
    event = get(client, "notifications", kind="dataset", target=x, token="owner")
    grant = target_grant(db, x)
    original = supply.describe
    with g.TestClient(service_app(db.settings)) as officer:

        def inspect_and_revoke(*args):
            visible = original(*args)
            g.change(officer, grant, None)
            return visible

        monkeypatch.setattr(supply, "describe", inspect_and_revoke)
        f.put(
            client,
            "notifications/" + event["eventId"] + "/acknowledgements",
            {"target": event["target"], "basis": "read"},
            token="owner",
            status=404,
        )
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.notification_ack"
        ).fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)


def test_subscribed_scope_is_no_longer_visible_when_only_another_scope_survives(
    client, db, monkeypatch
):
    _, target, base, _, first, _, path = prepare(client, db)
    g.change(client, target_grant(db, target), None)
    main = {
        "scopeKey": "main",
        "port": "dataset",
        "revision": base["modelRevision"],
        "fields": [["v"]],
    }
    other = main | {"scopeKey": "other"}
    rights = {
        "actions": ["query_supply", "verify_delivery"],
        "recipient": "owner",
        "supply": [main, other],
    }
    grant = g.grant(client, "dataset", target, rights, token="owner")["grant"]
    sent = snapshot(client, path, first["selection"])
    event = get(client, "notifications", kind="dataset", target=target, token="owner")
    original = supply.describe
    with (
        g.TestClient(service_app(db.settings)) as officer,
        monkeypatch.context() as patch,
    ):

        def narrow_after_lookup(*args):
            visible = original(*args)
            g.change(officer, grant, rights | {"supply": [other]})
            return visible

        patch.setattr(supply, "describe", narrow_after_lookup)
        f.put(
            client,
            "notifications/" + event["eventId"] + "/acknowledgements",
            {"target": event["target"], "basis": "read"},
            token="owner",
            status=404,
        )
    # 原交接查证仍获准，新增动态、旧范围重领和新通知不再开放。
    assert (
        get(client, "deliveries/" + sent["deliveryRef"], token="owner")["evidence"]
        == "L0"
    )
    get(
        client,
        "notifications",
        kind="dataset",
        target=target,
        token="owner",
        status=404,
    )
    snapshot(client, path, first["selection"], status=404)
    pull(client, path, 1, status=404)
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT (SELECT count(*) FROM service.notification_ack),
                      (SELECT count(*) FROM service.handoff)"""
        ).fetchone() == (0, 1)


def test_withdrawal_with_unconfirmed_receipt_stops_delivery_and_keeps_disposition(
    client, db
):
    _, x, _, one, origin, _, path = prepare(client, db)
    first = snapshot(client, path, origin["selection"])
    event = get(client, "notifications", kind="dataset", target=x, token="owner")
    call(
        client,
        "notifications/" + event["eventId"] + "/acknowledgements",
        target=event["target"],
        basis="read",
    )
    lineage.authorize(client)
    withdrawn = lineage.stop(client, one["source"])
    inventory = lineage.inventory(client, withdrawn)
    assert inventory["pendingExternal"] == 1
    assert inventory["items"][0]["deliveryRef"] == first["deliveryRef"]
    assert (
        snapshot(client, path, origin["selection"], status=409)["reason"]
        == "rebase_required"
    )
    assert pull(client, path, 1, status=409)["reason"] == "rebase_required"
    get(client, "notifications", kind="dataset", target=x, token="owner", status=404)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.receipt").fetchone() == (0,)
