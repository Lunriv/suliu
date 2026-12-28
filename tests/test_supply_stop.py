"""06.4 主动退出按选择定位，来源禁令按真实依赖阻断。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from suliu import queries

from . import test_governance as g
from . import test_lineage as l
from . import test_releases as r
from . import test_service_targets as t
from . import test_supply as s
from .test_service import get, known, query, service_app

base_db = g.db
db = s.db
client = s.client


def stop(
    api,
    ref,
    selection=None,
    *,
    allow=False,
    status=201,
    token="viewer",
    domain=g.A,
    **opts,
):
    instruction = {
        "scopeKey": "main",
        "recipient": "owner",
        "issuedAt": datetime.now(UTC).isoformat(),
        "reason": "end",
        "action": "stop_supply" if selection else "cancel_candidate",
        "selection": selection,
        "allowPrepared": allow,
    }
    return r.post(
        api,
        f"releases/{ref}/withdrawals",
        {"purpose": "use", "instruction": instruction | opts},
        domain,
        token=token,
        status=status,
    )


def inventory(api, ref, kind="supply_selection", **opts):
    return l.post(
        api,
        "lineage-queries",
        dict(
            start={"target": {"kind": kind, "ref": ref}},
            direction="forward",
            granularity="exit",
            **opts,
        ),
    )


def test_candidate_and_exact_selection(client, db):
    _, _, x, _, one, _ = s.setup(client, db)
    c = one["content"]
    doc = r.prepare(client, x, c, supply=s.WINDOW)["manifest"]["release"]
    assert "withdraw_release" in {
        o["operation"]
        for o in get(client, "capabilities", token="viewer")["operations"]
    }
    stop(client, doc, status=404, token="owner")
    stop(client, doc, status=404, recipient="other")
    stop(client, doc, status=422, allow=True)
    stop(
        client,
        doc,
        status=422,
        issuedAt=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
    )
    cancel = stop(client, doc)
    assert cancel["selection"] is None
    assert r.choose(client, doc, status=409)["reason"] == "target_stopped"
    stop(client, doc, status=409)
    first = s.publish(client, x, c)
    ref = first["manifest"]["release"]
    stop(client, ref, status=409)
    body = s.request(client, x)
    issued = query(client, body, token="owner")
    second = s.publish(client, x, c, first["selection"])
    back = r.choose(client, ref, second["selection"], "back")
    stop(client, ref, first["selection"], status=409)
    stop(client, second["manifest"]["release"], back["selection"], status=409)
    end = stop(client, ref, back["selection"])
    assert (
        end["effectiveAt"]
        == get(
            client,
            f"releases/{ref}/selections",
            token="viewer",
            scopeKey="main",
            expectedSelection=second["selection"],
            approval="back",
            recipient="owner",
        )["effectiveUntil"]
    )
    stop(client, ref, back["selection"], status=409)
    s.describe(client, x, status=404)
    assert not get(client, "capabilities", token="owner").get("supplies")
    query(client, body, 404, "owner")
    assert (
        get(client, "deliveries/" + issued["deliveryRef"], token="owner")["evidence"]
        == "L0"
    )
    assert r.choose(client, ref, approval="resume")["number"] == 4
    l.authorize(client)
    assert l.trace(client, back["selection"], "supply_selection")["matched"] == 0
    assert l.trace(client, ref, "release")["provided"] == 1
    assert any(
        row.get("stopDecision") == cancel["decision"]
        for row in inventory(client, doc, "release")["items"]
    )
    assert any(
        row.get("stopDecision") == end["decision"]
        for row in inventory(client, back["selection"])["items"]
    )


@pytest.mark.parametrize(
    "stage", ["before", "headers", "partial", "finish", "override"]
)
def test_stop_boundary(client, db, monkeypatch, stage):
    _, _, x, _, one, _ = s.setup(client, db)
    first = s.publish(client, x, one["content"])
    body = s.request(client, x, repeat=True)
    l.authorize(client)
    original = JSONResponse.__call__
    observed = []

    async def interrupt(self, scope, receive, send):
        if "X-Delivery-Ref" not in self.headers:
            return await original(self, scope, receive, send)
        if stage != "before":
            await send(
                {
                    "type": "http.response.start",
                    "headers": self.raw_headers,
                    "status": 200,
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
        end = await run_in_threadpool(
            stop,
            officer,
            first["manifest"]["release"],
            first["selection"],
            allow=stage in ("finish", "override"),
        )
        observed.append(end)
        pending = await run_in_threadpool(
            l.trace, officer, first["selection"], "supply_selection"
        )
        assert pending["provided"] == 0 and pending["unconfirmed"] == 1
        assert pending["items"][0]["stopDecision"] == end["decision"]
        if stage == "override":
            await run_in_threadpool(l.stop, officer, one["source"])
        if stage == "before":
            return await original(self, scope, receive, send)
        await send(
            {
                "type": "http.response.body",
                "body": self.body[10:] if stage == "partial" else self.body,
            }
        )

    with (
        g.TestClient(service_app(db.settings)) as officer,
        monkeypatch.context() as patch,
    ):
        patch.setattr(JSONResponse, "__call__", interrupt)
        if stage == "finish":
            query(client, body, token="owner")
        elif stage == "before":
            query(client, body, 404, "owner")
        else:
            with pytest.raises(ConnectionError, match="delivery stopped"):
                query(client, body, token="owner")
    assert len(observed) == 1
    page = l.trace(client, first["selection"], "supply_selection")
    assert (page["provided"], page["notSent"], page["unconfirmed"]) == (
        int(stage == "finish"),
        int(stage in ("before", "headers", "override")),
        int(stage == "partial"),
    )
    assert (
        page["items"][0]["observation"]
        == {
            "before": "not_started",
            "headers": "headers_only",
            "partial": "body_unknown",
            "finish": "complete",
            "override": "headers_only",
        }[stage]
    )
    query(client, body, 404, "owner")


def test_shared_targets_product_exit_and_ban(client, db):
    binding, model, x, _, base = t.prepare(client, db)
    s.permit(client, x)
    one = r.adopt(client, binding, x, base)
    c = one["content"]
    g.grant(
        client,
        "submission",
        one["source"],
        {
            "actions": ["process"],
            "includeIn": [x],
            "read": [["v"]],
            "project": [["v"]],
            "disclose": [["v"]],
            "recipient": "owner",
        },
        token="owner",
    )
    s.consumer(client, x, model)
    direct = known(one["source"], ("v",))
    ds = s.publish(client, x, c)
    asset = t.call(client, "assets", assetKey="same", composition=t.composition(x, x))[
        "asset"
    ]
    s.permit(client, asset, "asset")
    s.consumer(client, asset, model, "asset", ("one", "two"))
    other = s.publish(client, asset, c, kind="asset", ports=("one", "two"))
    terms = t.terms(t.service(client, model), x)
    terms["scopes"] = [
        {"purpose": "use", "recipient": "owner", "validFrom": "2021-01-01T00:00:00Z"}
    ]
    product = t.call(client, "products", serviceKey="service", commitment=terms)[
        "product"
    ]
    s.permit(client, product, "product")
    t.grant(client, "product", product, "manage_product")
    s.consumer(client, product, model, "product", ("out",))
    third = s.publish(client, product, c, kind="product", ports=("out",))
    before = s.request(client, product, "product")
    a_body = s.request(client, asset, "asset", repeat=True)
    query(client, s.request(client, x), token="owner")
    l.authorize(client)
    t.call(
        client,
        f"products/{product}/changes",
        200,
        action="exit",
        expectedVersion=1,
        basis="closing",
    )
    assert inventory(client, product, "product")["items"][0]["status"] == "active"
    r.choose(client, third["manifest"]["release"], third["selection"], "again", 409)
    end = stop(client, ds["manifest"]["release"], ds["selection"])
    s.describe(client, x, status=404)
    rows = []
    after = None
    while True:
        page = inventory(client, ds["selection"], limit=1, after=after)
        assert page["matched"] == 3
        rows.extend(page["items"])
        after = page["nextAfter"]
        if not after:
            break
    by = {row["selection"]: row for row in rows}
    assert by[ds["selection"]]["stopDecision"] == end["decision"]
    assert by[ds["selection"]]["provided"] == 1
    for active in (other, third):
        row = by[active["selection"]]
        assert row["status"] == "active" and row["responsible"] == "team"
        assert row["pins"][0]["adoption"] == one["selection"]
    query(client, direct, token="owner")
    query(client, a_body, token="owner")
    query(client, before, token="owner")
    order = l.stop(client, one["source"])
    closed = inventory(client, order["withdrawalRef"], "withdrawal")
    assert {row["selection"] for row in closed["items"]} == {
        other["selection"],
        third["selection"],
    }
    assert all(
        row["withdrawalRef"] == order["withdrawalRef"] and row["status"] == "stopped"
        for row in closed["items"]
    )
    assert l.inventory(client, order)["provided"] == 4
    assert not get(client, "capabilities", token="owner").get("supplies")
    for body in (a_body, before, direct):
        query(client, body, 404, "owner")
    r.choose(client, ds["manifest"]["release"], approval="again", status=404)
    with db.transaction() as tx:
        assert (
            tx.execute(
                "SELECT count(*) FROM storage.adoption WHERE revision_id=%s", (c,)
            ).fetchone()[0]
            == 1
        )
        assert (
            tx.execute(
                "SELECT count(*) FROM storage.representation WHERE submission_id=%s AND active",
                (one["source"],),
            ).fetchone()[0]
            == 1
        )


def test_candidate_competes_with_selection(client, db):
    _, _, x, _, one, _ = s.setup(client, db)
    doc = r.prepare(client, x, one["content"], supply=s.WINDOW)["manifest"]["release"]

    def send(cancel):
        action, body = (
            (
                "withdrawals",
                {
                    "instruction": {
                        "action": "cancel_candidate",
                        "reason": "end",
                        "scopeKey": "main",
                        "recipient": "owner",
                        "issuedAt": datetime.now(UTC).isoformat(),
                    }
                },
            )
            if cancel
            else ("selections", {"expectedSelection": None, "approval": "ok"})
        )
        return client.post(
            f"/api/v1/releases/{doc}/{action}",
            headers={"Authorization": "Bearer viewer"},
            json=s.USE | {"scope": ["batch"]} | body,
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send, [True, False])) == [201, 409]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT (SELECT count(*) FROM service.supply_stop)+(SELECT count(*) FROM service.selection)"
        ).fetchone() == (1,)


@pytest.mark.parametrize("fail", [False, True])
def test_last_frame_and_confirmation(client, db, monkeypatch, fail):
    _, _, x, _, one, _ = s.setup(client, db)
    current = s.publish(client, x, one["content"])
    selection = current["selection"]
    l.authorize(client)
    original = queries.observe
    seen = []

    def pending(database, ref, interruption, sent):
        stop(officer, current["manifest"]["release"], selection)
        seen.append(inventory(officer, selection)["items"][0])
        original(database, ref, interruption, sent)

    if fail:
        with db.transaction() as tx:
            tx.execute(
                "ALTER TABLE service.delivery ADD CONSTRAINT no_proof CHECK(false)"
            )
    with (
        g.TestClient(service_app(db.settings)) as officer,
        monkeypatch.context() as patch,
    ):
        patch.setattr(queries, "observe", pending)
        result = query(client, s.request(client, x), token="owner")
    assert seen[0]["unconfirmed"] == 1 and seen[0]["provided"] == 0
    row = inventory(client, selection)["items"][0]
    assert (row["unconfirmed"], row["provided"], row["notSent"]) == (
        int(fail),
        int(not fail),
        0,
    )
    history = l.trace(client, result["deliveryRef"], "delivery")["items"][0]
    assert history["evidence"] == (None if fail else "L0")
    assert history["stopDecision"] == row["stopDecision"]
    assert history["sendingAt"] <= row["stoppedAt"]
    if not fail:
        assert row["stoppedAt"] <= history["confirmedAt"]


def test_stop_preserves_pin_and_checks_authority(client, db):
    binding, x, base = r.setup(client, db, {"independent": True})
    one = r.adopt(client, binding, x, base, copyUntil="2099-01-01T00:00:00Z")
    with db.transaction() as tx:
        rep = str(
            tx.execute(
                "SELECT id FROM storage.representation WHERE content_id=%s AND active",
                (one["content"],),
            ).fetchone()[0]
        )
    doc = r.prepare(
        client,
        x,
        one["content"],
        representation=rep,
        retainUntil="2090-01-01T00:00:00Z",
    )["manifest"]["release"]
    chosen = r.choose(client, doc)
    stop(client, doc, chosen["selection"], recipient="consumer", status=404)
    g.grant(
        client,
        "dataset",
        x,
        {"actions": ["withdraw_release"], "releaseRecipients": ["consumer"]},
        token="owner",
    )
    stop(client, doc, chosen["selection"], recipient="consumer", token="owner")
    l.authorize(client)
    row = inventory(client, chosen["selection"])["items"][0]
    assert row["pins"][0]["representation"] == rep and row["pins"][0][
        "retainUntil"
    ].startswith("2090")
    assert row["provided"] == row["unconfirmed"] == 0
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT active FROM storage.representation WHERE id=%s", (rep,)
        ).fetchone() == (True,)
        assert not tx.execute("SELECT 1 FROM governance.restriction").fetchone()


def test_local_ban_keeps_independent_asset_port(client, db):
    binding, model, x, _, base = t.prepare(client, db)
    y, base_y = t.a.create(client, model, "independent")
    t.grant(client, "dataset", y, "bind_asset")
    s.permit(client, x)
    s.permit(client, y)
    one = r.adopt(client, binding, x, base)
    other = r.adopt(client, binding, y, base_y, "cd")
    s.allow(client, one["source"], x)
    s.allow(client, other["source"], y)
    asset = t.call(client, "assets", assetKey="pair", composition=t.composition(x, y))[
        "asset"
    ]
    s.permit(client, asset, "asset")
    s.consumer(client, asset, model, "asset", ("one", "two"))
    doc = r.prepare(
        client,
        asset,
        None,
        target={"kind": "asset", "ref": asset, "version": 1},
        supply=s.WINDOW,
        items=[
            {"port": "one", "content": one["content"]},
            {"port": "two", "content": other["content"]},
        ],
    )
    current = r.choose(client, doc["manifest"]["release"])
    both = s.request(client, asset, "asset")
    query(client, both, token="owner")
    l.authorize(client)
    order = l.stop(client, one["source"], scope={"purpose": "use"})
    assert inventory(client, order["withdrawalRef"], "withdrawal")["matched"] == 0
    assert inventory(client, current["selection"])["items"][0]["status"] == "active"
    page = l.inventory(client, order)
    assert page["inputs"] == page["provided"] == 1
    query(client, both, 403, "owner")
    remaining = s.request(client, asset, "asset")
    assert [i["port"] for i in remaining["inputs"]] == ["two"]
    query(client, remaining, token="owner")


def test_stop_and_switch_have_one_winner(client, db):
    _, _, x, _, one, _ = s.setup(client, db)
    selected = s.publish(client, x, one["content"])
    ref = selected["manifest"]["release"]
    prior = selected["selection"]
    next_ref = r.prepare(client, x, one["content"], prior, supply=s.WINDOW)["manifest"][
        "release"
    ]

    def send(ending):
        if ending:
            path = f"releases/{ref}/withdrawals"
            body = {
                "instruction": {
                    "action": "stop_supply",
                    "selection": prior,
                    "reason": "end",
                    "scopeKey": "main",
                    "recipient": "owner",
                    "issuedAt": datetime.now(UTC).isoformat(),
                    "allowPrepared": False,
                }
            }
        else:
            path = f"releases/{next_ref}/selections"
            body = {"expectedSelection": prior, "approval": "replace"}
        return client.post(
            "/api/v1/" + path,
            headers={"Authorization": "Bearer viewer"},
            json=s.USE | {"scope": ["batch"]} | body,
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(send, [True, False]))
    assert sorted(statuses) == [201, 409]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT active,release_id FROM service.supply_head"
        ).fetchone() == (
            statuses[1] == 201,
            UUID(next_ref if statuses[1] == 201 else ref),
        )
