"""发送边界故障注入。受理、查询、交接和查证都用实际用例及隔离数据库。"""

import pytest
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from . import test_governance as g
from .test_calculations import post, request_for
from .test_lineage import authorize, trace
from .test_service import AUTH, USE, get, known, permissions, query, service_app

db = g.db
client = g.client


def check_interrupted(client, db, monkeypatch, endpoint, body):
    # 发送故障置于 ASGI 应答适配端，确保已通过授权、计算及提交。
    original = JSONResponse.__call__
    ids = []

    async def interrupt(self, scope, receive, send):
        if "X-Delivery-Ref" not in self.headers:
            return await original(self, scope, receive, send)
        ids.append(self.headers["X-Delivery-Ref"])
        with db.transaction() as tx:
            assert tx.execute(
                "SELECT count(*) FROM service.handoff WHERE id=%s", (ids[-1],)
            ).fetchone() == (1,)
            assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (
                0,
            )
        if stage != "not_started":
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": self.raw_headers,
                }
            )
        if stage == "body_unknown":
            await send(
                {
                    "type": "http.response.body",
                    "body": self.body[:10],
                    "more_body": True,
                }
            )
        raise ConnectionError("interrupted")

    stages = ("not_started", "headers_only", "body_unknown")
    with monkeypatch.context() as patch:
        patch.setattr(JSONResponse, "__call__", interrupt)
        path = "/api/v1/" + endpoint
        for stage in stages:
            if stage == "not_started":
                assert client.post(path, headers=AUTH, json=body).status_code == 500
            else:
                with pytest.raises(ConnectionError):
                    client.post(path, headers=AUTH, json=body)
            info = get(client, "deliveries/" + ids[-1])
            assert info["observation"] == stage
            assert info["evidence"] is None and info["providedMembers"] is None
            assert info["authorizedMembers"] == 2
            assert info["missing"] == ["complete_response"]
            assert info["observedBytes"] == (10 if stage == "body_unknown" else 0)
    assert len(set(ids)) == len(stages)
    return dict(zip(ids, stages, strict=True))


def test_unsent_headers_partial_and_unconfirmed(client, db, monkeypatch):
    ref = g.load_batch(client)
    g.grant(client, "submission", str(ref), permissions())
    body = known(ref, ("name",))
    check_interrupted(client, db, monkeypatch, "queries", body)
    with db.transaction() as tx:
        tx.execute(
            "ALTER TABLE service.delivery ADD CONSTRAINT reject_confirmation CHECK (false)"
        )
    reply = query(client, body)
    assert reply["result"] == [{"c0": "first"}, {"c0": "second"}]
    detail = get(client, "deliveries/" + reply["deliveryRef"])
    assert detail["observation"] == "unconfirmed"
    assert detail["evidence"] is None and detail["providedMembers"] is None
    assert detail["authorizedMembers"] == 2
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (4,)


def test_calculation_delivery_boundaries(client, db, monkeypatch):
    ref = g.load_batch(client)
    g.grant(client, "submission", str(ref), permissions())
    g.grant(client, "domain", None, {"actions": ["evaluate"]})
    authorize(client)
    req = request_for(ref, "name")
    graph = req["definition"]
    graph["parameters"] = [{"key": "accept", "spec": {"value": {"type": "boolean"}}}]
    (out,) = graph["outputs"]
    graph["nodes"].append(
        {
            "key": "select",
            "source": out["source"],
            "ports": [
                {
                    "key": "rows",
                    "predicate": {"parameter": "accept"},
                    "outputs": [{"key": "value", "expr": ["display"]}],
                }
            ],
        }
    )
    out["source"] = {"node": "select", "port": "rows"}
    req["parameters"] = {"accept": True}
    preview = {"evaluation": req}
    body = USE | {"kind": "calculation", **preview}
    interrupted = check_interrupted(
        client, db, monkeypatch, "evaluations", USE | preview
    )
    interrupted |= check_interrupted(client, db, monkeypatch, "queries", body)

    direct = post(client, "evaluations", preview)
    via_query = query(client, body)
    assert direct["outputs"] == via_query["outputs"]
    (port,) = direct["outputs"]
    assert port["rows"] == [{"value": "first"}, {"value": "second"}]
    assert "internal" not in str(direct)
    sent = {direct["deliveryRef"], via_query["deliveryRef"]}
    assert len(sent) == 2
    for receipt in sent:
        proof = get(client, "deliveries/" + receipt)
        assert proof["evidence"] == "L0" and proof["providedMembers"] == 2
        (record,) = trace(client, receipt, "delivery")["items"]
        (source,) = record["processingInputs"]
        assert source["submission"] == str(ref)
        assert any(
            dep["path"] == ["internal"]
            and any(
                reason["operation"] == "internal_filter" for reason in dep["reasons"]
            )
            for dep in source["dependencies"]
        )
    expected = interrupted | dict.fromkeys(sent, "complete")
    assert len(expected) == 8
    seen = {}
    cursor = None
    while True:
        hidden = trace(client, ref, scope={"path": ["internal"]}, after=cursor)
        assert hidden["matched"] == len(expected) and hidden["items"]
        assert (hidden["provided"], hidden["notSent"], hidden["unconfirmed"]) == (
            2,
            4,
            2,
        )
        for item in hidden["items"]:
            key = item["deliveryRef"]
            assert key in expected and key not in seen
            seen[key] = item["observation"]
        cursor = hidden["nextAfter"]
        assert hidden["truncated"] == bool(cursor)
        if not cursor:
            break
    assert seen == expected

    # 只换布尔参数，合法空集仍有一次完整交接。
    empty = query(
        client, body | {"evaluation": req | {"parameters": {"accept": False}}}
    )
    (port,) = empty["outputs"]
    assert port["rows"] == [] and not port["truncated"]
    proof = get(client, "deliveries/" + empty["deliveryRef"])
    assert proof["observation"] == "complete" and proof["evidence"] == "L0"
    assert proof["providedMembers"] == proof["authorizedMembers"] == 0
    assert not proof["missing"]
    sent.add(empty["deliveryRef"])

    # 已证的交付不受影响，下一次正文虽已收到，写入确认失败。
    with db.transaction() as tx:
        tx.execute(
            "ALTER TABLE service.delivery ADD CONSTRAINT reject_confirmation CHECK (false) NOT VALID"
        )
    reply = post(client, "evaluations", preview)
    assert reply["outputs"] == direct["outputs"]
    pending = get(client, "deliveries/" + reply["deliveryRef"])
    assert pending["observation"] == "unconfirmed"
    assert pending["evidence"] is None and pending["providedMembers"] is None
    assert pending["authorizedMembers"] == 2
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (10,)
        assert {
            row[0] for row in tx.execute("SELECT id::text FROM service.delivery")
        } == sent


def test_limits_are_not_empty_or_sent(client, db):
    ref = g.load_batch(client)
    g.grant(client, "submission", str(ref), permissions())
    for cap, reason in [
        ({"max_members": 2}, "input_limit"),
        ({"max_response_bytes": 128}, "response_limit"),
    ]:
        with TestClient(service_app(db.settings.model_copy(update=cap))) as api:
            result = query(api, known(ref, ("name",)) | {"limit": 1}, 422)
            assert result["reason"] == reason
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
