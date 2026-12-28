"""U07 对照同一交接的真实依赖、公开权限和停供范围。"""

from datetime import UTC, datetime, timedelta

from . import test_governance as g
from .test_service import USE, get, known, permissions, query

db = g.db
client = g.client
MANAGE = {"domain": "A", "purpose": "govern"}
FILTER = {"path": ["flag"], "value": "yes"}


def authorize(api, domain=g.A):
    g.grant(
        api,
        "domain",
        None,
        {"actions": ["trace", "withdraw"]},
        domain,
        token="viewer",
        purpose="govern",
    )


def post(api, path, body, *, status=200, token="viewer", ctx=MANAGE):
    res = api.post(
        "/api/v1/" + path, headers={"Authorization": "Bearer " + token}, json=ctx | body
    )
    assert res.status_code == status, res.text
    return res.json()


def trace(
    api,
    ref,
    kind="submission",
    scope=None,
    *,
    status=200,
    token="viewer",
    ctx=MANAGE,
    binding=None,
    **params,
):
    target = {"kind": kind, "ref": str(ref), "binding": binding}
    return post(
        api,
        "lineage-queries",
        {
            "start": {"target": target, "scope": scope or {}},
            "direction": "backward" if kind == "delivery" else "forward",
            "granularity": "member",
            **params,
        },
        status=status,
        token=token,
        ctx=ctx,
    )


def stop(
    api,
    ref,
    scope=None,
    kind="submission",
    *,
    status=201,
    token="viewer",
    ctx=MANAGE,
    binding=None,
    **params,
):
    return post(
        api,
        "withdrawals",
        {
            "instruction": {
                "target": {"kind": kind, "ref": str(ref), "binding": binding},
                "scope": scope or {},
                "action": "stop_use",
                "instructionRef": "verified-order",
                "issuedAt": datetime.now(UTC).isoformat(),
                **params,
            }
        },
        status=status,
        token=token,
        ctx=ctx,
    )


def inventory(api, order, **kwargs):
    return get(
        api,
        "withdrawals/" + order["withdrawalRef"],
        token="viewer",
        purpose="govern",
        **kwargs,
    )


def setup(api):
    ref = g.load_batch(api)
    g.grant(api, "submission", str(ref), permissions())
    authorize(api)
    return ref


def test_trace_real_conditions_and_history(client, db):
    ref = setup(client)
    plain = known(ref, ("name",))
    first = query(client, plain)["deliveryRef"]
    second = query(client, plain | {"filter": FILTER, "distinct": True})["deliveryRef"]
    assert (
        trace(client, ref, scope={"path": ["flag"]})["items"][0]["deliveryRef"]
        == second
    )
    hidden = trace(client, ref, scope={"path": ["internal"]})
    assert {r["deliveryRef"] for r in hidden["items"]} == {first, second}
    assert hidden["provided"] == 2 and "keep" not in str(hidden)
    (back,) = trace(client, second, "delivery")["items"]
    assert back["inputScope"]["positions"] == [0, 1, 2]
    assert back["providedPositions"] == [1]
    assert back["role"] == "source" and back["ordinal"] == 0
    assert back["submission"] == str(ref)
    assert back["predicateIndex"] == 0 and "yes" not in str(back)
    assert {d["operation"] for dep in back["dependencies"] for d in dep["reasons"]} == {
        "filter",
        "projection",
        "distinct",
        "internal_filter",
    }
    assert trace(client, back["source"], "source")["matched"] == 2
    assert trace(client, ref, scope={"path": ["flag"], "position": 0})["matched"] == 1
    trace(client, second, "delivery", token="user", ctx=USE, status=403)
    stop(client, ref, token="user", ctx=USE, status=403)
    stop(
        client,
        ref,
        issuedAt=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
        status=422,
    )
    order = stop(client, ref, {"path": ["flag"]})
    info = inventory(client, order)
    assert info["decisionRef"] == order["decisionRef"]
    assert info["matched"] == info["pendingExternal"] == 1
    assert info["items"][0]["deliveryRef"] == second
    assert info["items"][0]["pending"] == "external_disposition"
    assert trace(client, second, "delivery")["items"] == [back]
    query(client, plain | {"filter": FILTER}, 403)
    assert query(client, plain)["result"] == [{"c0": "first"}, {"c0": "second"}]
    assert get(client, "deliveries/" + second)["evidence"] == "L0"
    (query_op,) = get(client, "capabilities", target=ref, operation="query")[
        "operations"
    ]
    assert not query_op["fields"]["filters"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (3,)


def test_expression_membership_and_full_inventory(client):
    from .test_evaluation import ROWS, SCHEMA
    from .test_sources import submit

    source = g.setup_source(client, descriptor=SCHEMA)
    ref = submit(client, source, ROWS, count=3)["submission"]
    authorize(client)
    paths = [["a"], ["b"], ["n"]]
    p = {
        "describe": paths,
        "read": paths,
        "project": paths,
        "expression": paths[:2],
        "disclose": paths,
        "recipient": "user",
        "actions": ["list"],
    }
    old = g.grant(client, "submission", ref, p)
    body = known(ref, ("n",))
    combined = body | {
        "projection": [
            {"key": "z", "path": ["a"], "add": ["b"]},
            {"key": "v", "path": ["a"]},
        ],
        "distinct": True,
        "limit": 1,
    }
    receipts = {query(client, combined)["deliveryRef"] for _ in range(4)}
    query(client, body)
    report = trace(client, ref, scope={"path": ["a"]}, limit=1)
    assert report["matched"] == 4 and report["truncated"]
    (first,) = report["items"]
    assert len(first["dependencies"]) == 1
    assert {reason["operation"] for reason in first["dependencies"][0]["reasons"]} == {
        "expression",
        "projection",
        "distinct",
    }
    assert "repeatable_prefix" in first["missing"] and first["providedMembers"] == 1
    assert (
        first["inputScope"]["positions"] == [0, 1, 2]
        and len(first["providedPositions"]) == 1
    )
    assert trace(client, ref, scope={"path": ["b"], "position": 2})["matched"] == 4
    order = stop(client, ref, {"path": ["b"], "position": 2})
    query(client, combined, 403)
    query(client, body)
    pages = inventory(client, order, limit=2)
    assert pages["matched"] == pages["pendingExternal"] == 4 and pages["truncated"]
    last = inventory(client, order, limit=2, after=pages["nextAfter"])
    assert not last["truncated"] and last["matched"] == 4
    assert {e["deliveryRef"] for e in pages["items"] + last["items"]} == receipts
    g.change(client, old["grant"], p | {"positions": [0, 1]})
    query(client, combined)
    assert inventory(client, order)["matched"] == 4
    assert trace(client, ref, scope={"path": ["b"]})["matched"] == 5


def test_unknown_coordinate_widens_only_within_granted_instruction(client):
    ref = setup(client)
    body = known(ref, ("name",))
    g.grant(client, "submission", str(ref), permissions(), purpose="another")
    query(client, body)
    query(client, body | {"purpose": "another"})
    trace(client, ref, scope={"path": ["unknown"]}, status=422)
    partial = stop(client, ref, {"path": ["object", "unresolved"]})
    assert partial["blockedScope"]["path"] == ["object"]
    assert inventory(client, partial)["matched"] == 0
    query(client, body)
    order = stop(
        client,
        ref,
        {"path": ["unknown"], "position": 4, "purpose": "use", "subject": "user"},
    )
    assert set(order["unresolved"]) == {"path", "position"}
    assert (
        order["blockedScope"]["path"] is None
        and order["blockedScope"]["position"] is None
    )
    assert inventory(client, order)["matched"] == 2
    query(client, body, 403)
    query(client, body | {"purpose": "another"})


def test_binding_history_and_restart(db):
    from uuid import UUID

    from suliu.access import describe

    from .test_postgres import running_server
    from .test_registry import FLAT, FLAT_ROW, contract, draft, issue
    from .test_registry import post as write
    from .test_service import service_app
    from .test_sources import submit

    def register(api, kind, ref, *actions):
        return g.grant(
            api, kind, ref, {"actions": actions}, token="owner", purpose="register"
        )

    def revise(api, previous, payload):
        with db.transaction() as tx:
            definition = str(
                tx.execute(
                    "SELECT definition_id FROM model.revision WHERE id=%s", (previous,)
                ).fetchone()[0]
            )
        register(api, "definition", definition, "revise")
        revised = write(api, f"definitions/{definition}/revisions", payload, status=201)
        register(api, "revision", revised["revision"], "bind", "issue")
        issue(api, revised, previous=previous)
        return revised["revision"]

    p = {
        "actions": ["list", "verify_delivery"],
        "describe": [["n"]],
        "read": [["n"]],
        "project": [["n"]],
        "disclose": [["n"]],
        "recipient": "user",
    }
    with running_server(db.settings, service_app) as api:
        binding = g.setup_source(api, descriptor=FLAT)
        source = binding["source"]
        ref = submit(api, binding, [FLAT_ROW], count=1)["submission"]
        g.grant(api, "submission", ref, p)
        authorize(api)
        (op,) = get(api, "capabilities", target=ref, operation="query")["operations"]
        old = known(ref, ("n",)) | {"inputs": op["inputs"]}
        receipt = query(api, old)["deliveryRef"]
        (original,) = trace(api, receipt, "delivery")["items"]
        revised = FLAT | {"fields": FLAT["fields"] | {"n": {"value": {"type": "text"}}}}
        model = revise(
            api, original["modelRevision"], draft(revised, original["modelRevision"])
        )
        agreement = revise(
            api,
            original["contractRevision"],
            contract(model, original["contractRevision"]),
        )
        register(api, "source", source, "rebind")
        second = write(
            api,
            f"sources/{source}/bindings",
            {"expectedRevision": 1, "contractRevision": agreement},
            status=201,
        )
        now = datetime.now(UTC)
        write(
            api,
            "grants",
            {
                "purpose": "manage",
                "expectedRevision": None,
                "grant": {
                    "subject": "owner",
                    "actor": "owner",
                    "role": "member",
                    "purpose": "send",
                    "target": {"kind": "source", "ref": source, "binding": 2},
                    "permissions": {"actions": ["submit"]},
                    "validFrom": (now - timedelta(minutes=1)).isoformat(),
                    "validUntil": (now + timedelta(hours=1)).isoformat(),
                },
            },
            token="admin",
            status=201,
        )
        current = submit(api, second, [FLAT_ROW | {"n": "text"}], count=1)["submission"]
        g.grant(
            api,
            "submission",
            current,
            p | {"filters": [{"path": ["n"], "value": "text"}]},
        )
        query(api, known(current, ("n",)))
        b = g.setup_source(api, g.B, FLAT)
        other = submit(api, b, [FLAT_ROW], g.B, count=1)["submission"]
        g.grant(api, "submission", other, p, g.B)
        authorize(api, g.B)
        trace(api, receipt, "delivery", ctx=MANAGE | {"domain": "B"}, status=404)
        stop(api, ref, ctx=MANAGE | {"domain": "B"}, status=404)
        order = stop(api, source, {"path": ["n"]}, "source", binding=1)
    with running_server(db.settings, service_app) as api:
        query(api, old, 403)
        assert (
            get(api, "capabilities", target=ref, operation="query")["operations"] == []
        )
        assert trace(api, receipt, "delivery")["items"] == [original]
        assert get(api, "deliveries/" + receipt)["evidence"] == "L0"
        assert inventory(api, order)["pendingExternal"] == 1
        (current_field,) = describe(db, g.ctx(), UUID(current))
        (current_op,) = get(api, "capabilities", target=current, operation="query")[
            "operations"
        ]
        assert current_op["fields"]["filters"][0]["value"] == "text"
        assert [p.value for p in current_field.predicates] == ["text"]
        assert query(api, known(current, ("n",)))["result"] == [{"c0": "text"}]
        query(api, known(other, ("n",)) | {"domain": "B"})
        complete = stop(api, source, kind="source")
        assert inventory(api, complete)["matched"] == 3
        query(api, known(current, ("n",)), 403)
        query(api, known(other, ("n",)) | {"domain": "B"})


def test_withdrawal_receipt_and_history_budget(client, db):
    from fastapi.testclient import TestClient

    from .test_service import service_app

    ref = setup(client)
    body = known(ref, ("name",))
    denied = stop(client, ref, {"subject": "甲" * 3000}, status=422)
    assert denied["reason"] == "response_limit"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM governance.restriction").fetchone() == (
            0,
        )
        assert tx.execute(
            "SELECT count(*) FROM governance.audit WHERE action='withdraw'"
        ).fetchone() == (0,)
    refs = {query(client, body)["deliveryRef"] for _ in range(7)}
    with TestClient(
        service_app(db.settings.model_copy(update={"max_members": 10}))
    ) as viewer:
        page = trace(viewer, ref)
        assert page["truncated"] and 0 < len(page["items"]) < 7
        token = page["nextAfter"]
        assert token not in refs
        trace(viewer, ref, after=token, granularity="query", status=409)
        trace(viewer, ref, after=token, scope={"path": ["name"]}, status=409)
        trace(viewer, ref, after=page["items"][0]["deliveryRef"], status=409)
        seen = []
        while True:
            assert page["matched"] == page["provided"] == 7
            seen.extend(item["deliveryRef"] for item in page["items"])
            if not page["nextAfter"]:
                break
            page = trace(viewer, ref, after=page["nextAfter"])
        assert len(seen) == len(refs) and set(seen) == refs
    order = stop(client, ref, instructionRef="x" * 8300)
    page = inventory(client, order, limit=1)
    assert page["instruction"] is None and page["pendingExternal"] == 7
    assert page["decisionRef"] == order["decisionRef"]
    other = stop(client, ref)
    inventory(client, other, after=page["nextAfter"], status=409)
    inventory(client, order, after=token, status=409)
    query(client, body, 403)
