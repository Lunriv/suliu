"""在真实交接结束、ASGI 发送头和正文的分界点插入同一域的停供指令。"""

import pytest
from fastapi.concurrency import run_in_threadpool
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from suliu import queries

from . import test_governance as g
from .test_lineage import FILTER, inventory, setup, stop, trace
from .test_postgres import mounted
from .test_service import AUTH, known, query, service_app

db = g.db
client = g.client


@pytest.fixture
def officer(db):
    with TestClient(service_app(db.settings)) as api:
        yield api


STAGES = ["before_headers", "after_headers", "partial"]


@pytest.mark.parametrize("stage", STAGES)
def test_stop_at_send_boundary(client, monkeypatch, stage, officer):
    check_stop(client, monkeypatch, stage, officer)


@pytest.mark.parametrize("stage", STAGES)
def test_mounted_stop_at_send_boundary(db, monkeypatch, stage, officer):
    prefix = "/unit/platform"
    host = mounted(service_app(db.settings), prefix)
    with TestClient(host, base_url="http://testserver" + prefix) as client:
        check_stop(client, monkeypatch, stage, officer)


def check_stop(client, monkeypatch, stage, officer):
    ref = setup(client)
    body = known(ref, ("name",)) | {"filter": FILTER}
    original = JSONResponse.__call__
    attempts = []

    async def interrupt(self, scope, receive, send):
        receipt = self.headers.get("X-Delivery-Ref")
        if receipt is None:
            return await original(self, scope, receive, send)
        pool = scope["state"]["db"].pool
        assert pool.get_stats()["pool_available"] == pool.get_stats()["pool_size"]
        if stage != "before_headers":
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": self.raw_headers,
                }
            )
        if stage == "partial":
            await send(
                {
                    "type": "http.response.body",
                    "body": self.body[:10],
                    "more_body": True,
                }
            )
        assert pool.get_stats()["pool_available"] == pool.get_stats()["pool_size"]
        order = await run_in_threadpool(stop, officer, ref, {"path": ["flag"]})
        attempts.append((receipt, order))
        if stage == "before_headers":
            return await original(self, scope, receive, send)
        await send(
            {
                "type": "http.response.body",
                "body": self.body[10:] if stage == "partial" else self.body,
            }
        )

    with monkeypatch.context() as patch:
        patch.setattr(JSONResponse, "__call__", interrupt)
        if stage == "before_headers":
            assert query(client, body, 403)["reason"] == "forbidden"
        else:
            with pytest.raises(ConnectionError, match="delivery stopped"):
                client.post("/api/v1/queries", headers=AUTH, json=body)
    ((receipt, order),) = attempts
    info = inventory(client, order)
    assert info["matched"] == 1 and info["provided"] == 0
    (row,) = info["items"]
    assert row["deliveryRef"] == receipt
    assert (
        row["observation"]
        == {
            "before_headers": "not_started",
            "after_headers": "headers_only",
            "partial": "body_unknown",
        }[stage]
    )
    assert row["observedBytes"] == (10 if stage == "partial" else 0)
    assert info["pendingTransmission"] == int(stage == "partial")
    assert trace(client, receipt, "delivery")["items"][0]["providedPositions"] is None
    query(client, body, 403)
    query(client, known(ref, ("name",)))
    assert inventory(client, order)["matched"] == 1


def test_last_frame_in_flight_then_confirmed(client, db, monkeypatch, officer):
    ref = setup(client)
    body = known(ref, ("name",))
    original = queries.observe
    observed = []

    def during_confirmation(database, receipt, interruption, sent):
        order = stop(officer, ref)
        pending = inventory(officer, order)
        assert pending["items"][0]["observation"] == "in_flight_or_unconfirmed"
        assert pending["pendingTransmission"] == 1 and pending["provided"] == 0
        observed.append(order)
        original(database, receipt, interruption, sent)

    monkeypatch.setattr(queries, "observe", during_confirmation)
    reply = query(client, body)
    final = inventory(client, observed[0])
    assert final["pendingExternal"] == 1 and final["pendingTransmission"] == 0
    assert final["items"][0]["deliveryRef"] == reply["deliveryRef"]
    query(client, body, 403)


def test_confirmation_write_failure_is_not_a_negative(client, db):
    ref = setup(client)
    with db.transaction() as tx:
        tx.execute(
            "ALTER TABLE service.delivery ADD CONSTRAINT deny_confirmation CHECK (false)"
        )
    reply = query(client, known(ref, ("name",)))
    order = stop(client, ref, {"path": ["internal"]})
    info = inventory(client, order)
    assert info["provided"] == info["notSent"] == 0
    assert info["pendingTransmission"] == 1
    (item,) = info["items"]
    assert (
        item["deliveryRef"] == reply["deliveryRef"]
        and item["pending"] == "verify_transmission"
    )
    assert item["providedMembers"] is None and item["evidence"] is None
    query(client, known(ref, ("name",)), 403)


def test_order_committed_during_evaluation_prevents_handoff(
    client, db, monkeypatch, officer
):
    ref = setup(client)
    body = known(ref, ("name",))
    approve = queries.approve_result
    orders = []

    def withdraw_after_read(tx, ctx, result, **options):
        assert result.read.members
        orders.append(stop(officer, ref, {"path": ["flag"]}))
        return approve(tx, ctx, result, **options)

    with monkeypatch.context() as patch:
        patch.setattr(queries, "approve_result", withdraw_after_read)
        query(client, body | {"filter": FILTER}, 403)
    (order,) = orders
    assert inventory(client, order)["matched"] == 0
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
        assert tx.execute(
            "SELECT count(*) FROM governance.audit WHERE restriction_id=%s AND result='denied'",
            (order["withdrawalRef"],),
        ).fetchone() == (1,)
    query(client, body)


def test_closed_grant_cannot_send_prepared_body(client, db, monkeypatch):
    """同主体同目标的后继许可不接管旧交接。"""
    from .test_service import permissions

    ref = g.load_batch(client)
    grant = g.grant(client, "submission", str(ref), permissions())
    original = queries.check_send
    stages = []
    with TestClient(service_app(db.settings)) as officer:

        def intercept(database, ctx, delivery, approval, *, body):
            stages.append(body)
            if body:
                g.change(officer, grant["grant"], {"actions": ["verify_delivery"]})
            return original(database, ctx, delivery, approval, body=body)

        monkeypatch.setattr(queries, "check_send", intercept)
        with pytest.raises(ConnectionError, match="delivery stopped"):
            query(client, known(ref, ("name",)))
    assert stages == [False, True]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT interruption,sending_at FROM service.handoff"
        ).fetchall() == [("headers_only", None)]
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (0,)
        assert tx.execute(
            "SELECT count(*) FROM governance.audit WHERE grant_id=%s AND result='denied' AND details->>'reason'='approval_changed'",
            (grant["grant"],),
        ).fetchone() == (1,)
