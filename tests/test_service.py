"""T15 公开协议联验，测试客户端只从 HTTP 发现目标、可用字段和绑定。"""

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from suliu.api import create_app
from suliu.computation.plan import Output, Plan
from suliu.sources import Sources, SourceTarget

from . import test_governance as g
from .test_postgres import running_server
from .test_registry import FLAT, FLAT_ROW, NESTED, A, B
from .test_sources import submit

db = g.db
client = g.client
USE = {"domain": "A", "purpose": "use"}
AUTH = {"Authorization": "Bearer user"}


def get(api, route, *, token="user", status=200, domain="A", purpose="use", **params):
    reply = api.get(
        "/api/v1/" + route,
        headers={"Authorization": "Bearer " + token},
        params={"domain": domain, "purpose": purpose, **params},
    )
    assert reply.status_code == status, reply.text
    return reply.json()


def query(api, body, status=200, token="user"):
    reply = api.post(
        "/api/v1/queries", headers={"Authorization": "Bearer " + token}, json=body
    )
    assert reply.status_code == status, reply.text
    return reply.json()


def known(ref, *paths):
    return USE | {
        "inputs": [
            {
                "role": "source",
                "ordinal": 0,
                "target": {"kind": "source_slice", "ref": str(ref)},
            }
        ],
        "projection": [{"key": f"c{i}", "path": list(p)} for i, p in enumerate(paths)],
    }


def permissions():
    return g.LIMITED | {"recipient": "user", "actions": ["list", "verify_delivery"]}


def test_discovery_and_evidence(client, db):
    ref = g.load_batch(client)
    grant = g.grant(client, "submission", str(ref), permissions())
    cat = get(client, "catalog")
    (entry,) = cat["items"]
    assert entry["target"]["ref"] == str(ref)
    spec = get(client, "capabilities", target=entry["description"]["target"])
    assert "internal" not in str(spec) and "secret" not in str(spec)
    rev = get(client, "revisions/" + entry["revision"], target=ref)
    assert spec["descriptor"] == rev["descriptor"]
    get(client, "revisions/" + entry["revision"], status=404)
    op = next(o for o in spec["operations"] if o["operation"] == "query")
    assert op["fields"]["project"] == [["name"]]
    assert "y" not in rev["descriptor"]["fields"]["array"]["value"]["items"]["fields"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
    body = USE | {
        "inputs": op["inputs"],
        "projection": [{"key": "c0", "path": op["fields"]["project"][0]}],
        "filter": op["fields"]["filters"][0],
    }
    response = query(client, body)
    direct = query(
        client, known(ref, ("name",)) | {"filter": {"path": ["flag"], "value": "yes"}}
    )
    receipt = response.pop("deliveryRef")
    assert receipt != direct.pop("deliveryRef")
    assert response == direct and response["result"] == [{"c0": "second"}]
    assert "flag" not in str(response) and "internal" not in str(response)
    detail = get(client, "deliveries/" + receipt)
    assert detail["providedMembers"] == 1 and detail["evidence"] == "L0"
    assert "second" not in str(detail)
    assert get(client, "deliveries/" + receipt) == detail
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (2,)
        evidence = tx.execute(
            """SELECT i.submission_id,i.role_key,i.ordinal,i.dependencies,i.input_scope,
                   h.output_basis,h.query_basis,r.details,d.details,d.grant_id
            FROM service.delivery_input i JOIN service.handoff h ON h.id=i.delivery_id
            JOIN governance.audit r ON r.id=i.read_decision
            JOIN governance.audit d ON d.id=h.disclosure_id
            WHERE i.delivery_id=%s AND i.submission_id=%s""",
            (receipt, ref),
        ).fetchone()
        assert evidence[:3] == (ref, "source", 0)
        assert evidence[3] == [["flag"], ["internal"], ["name"]]
        assert evidence[4]["positions"] == [0, 1, 2] and evidence[5]["positions"] == [1]
        assert evidence[6]["predicate"]["path"] == ["flag"]
        assert evidence[7]["predicate"] == 0 and evidence[8]["recipient"] == "user"
        assert str(evidence[9]) == grant["grant"]
    for path in [("flag",), ("internal",), ("object",), ("array",), ("unknown",)]:
        denied = query(client, known(ref, path), 403)
        assert denied["reason"] == "forbidden" and path[0] not in str(denied)
    query(client, body | {"purpose": "other"}, 404)
    query(client, body | {"filter": op["fields"]["filters"][1]})
    g.change(
        client, grant["grant"], {"actions": ["verify_delivery"], "describe": [["name"]]}
    )
    query(client, body, 403)
    assert get(client, "deliveries/" + receipt) == detail
    assert get(client, "catalog")["items"] == []
    get(client, "deliveries/" + receipt, token="viewer", status=404)
    g.grant(
        client,
        "submission",
        str(ref),
        {
            "describe": g.ALL,
            "read": g.ALL,
            "project": g.ALL,
            "disclose": g.ALL,
            "recipient": "viewer",
        },
        token="viewer",
    )
    all_fields = query(
        client, known(ref, ("object",), ("array",), ("object", "label")), token="viewer"
    )
    assert (
        all_fields["result"]
        == [
            {
                "c0": {"label": "value", "flag": "secret"},
                "c1": [{"x": "x", "y": "y"}],
                "c2": "value",
            }
        ]
        * 3
    )


def service_app(settings):
    return create_app(settings, authenticate=g.identify, grant_authority=g.authority)


def decode(reply):
    # 只有公开类型、编码和输出键参与解码。缺失、显式空和数组位置分别保留。
    def read(value, raw):
        if raw is None:
            return None
        encoding = reply["encoding"][value["type"]]
        if encoding == "ordered-array":
            return [read(value["items"], item) for item in raw]
        if encoding == "keyed-object":
            return {
                k: read(value["fields"][k]["value"], item) for k, item in raw.items()
            }
        if encoding == "base10-string":
            assert isinstance(raw, str)
            return int(raw)
        if encoding == "fixed-point-string":
            assert isinstance(raw, str)
            return Decimal(raw)
        if encoding == "iso8601-with-offset":
            return datetime.fromisoformat(raw)
        return raw

    return [
        {k: read(reply["descriptor"]["fields"][k]["value"], v) for k, v in row.items()}
        for row in reply["result"]
    ]


def discover_and_read(api, domain):
    paths = api.get("/openapi.json").json()["paths"]
    root = get(api, "capabilities", domain=domain)

    def endpoint(spec, op):
        entry = next(item for item in spec["operations"] if item["operation"] == op)
        (binding,) = entry["bindings"]
        (url,) = [
            url
            for url, methods in paths.items()
            for method in methods.values()
            if method["operationId"] == binding["operationId"]
        ]
        return url, entry

    catalog, _ = endpoint(root, "catalog")
    context = {"domain": domain, "purpose": "use"}
    listing = api.get(catalog, params=context, headers=AUTH).json()
    (item,) = listing["items"]
    spec = get(api, "capabilities", domain=domain, target=item["target"]["ref"])
    url, operation = endpoint(spec, "query")
    fields = operation["fields"]
    projections = [{"key": p[0], "path": p} for p in fields["project"] if len(p) == 1]
    body = context | {"inputs": operation["inputs"], "projection": projections}
    reply = api.post(url, json=body, headers=AUTH)
    assert reply.status_code == 200, reply.text
    assert reply.headers["x-delivery-ref"] == reply.json()["deliveryRef"]
    return decode(reply.json()), reply.json()


def test_independent_http_client_and_restart(db):
    with running_server(db.settings, service_app) as api:
        for domain, model, rows, paths in [
            (
                A,
                FLAT,
                [
                    FLAT_ROW | {"id": 9007199254740993},
                    FLAT_ROW | {"id": "1", "t": "2026-05-01T00:00:00Z"},
                ],
                [[k] for k in FLAT["fields"]],
            ),
            (
                B,
                NESTED,
                [
                    {"items": [{"n": False}, {"n": True}]},
                    {"items": [], "n": None},
                    {"items": [], "n": ""},
                ],
                [["items", "n"], ["n"]],
            ),
        ]:
            binding = g.setup_source(api, domain, model)
            ref = submit(api, binding, rows, domain, count=len(rows))["submission"]
            g.grant(
                api,
                "submission",
                ref,
                {
                    "actions": ["list", "verify_delivery"],
                    "describe": paths,
                    "read": paths,
                    "project": paths,
                    "disclose": paths,
                    "recipient": "user",
                },
                domain,
            )
        flat, out = discover_and_read(api, "A")
        assert flat == [
            {
                "id": 9007199254740993,
                "n": Decimal("20.00"),
                "t": datetime.fromisoformat(FLAT_ROW["t"]),
                "tag": "a",
            },
            {
                "id": 1,
                "n": Decimal("20.00"),
                "t": datetime.fromisoformat(FLAT_ROW["t"]),
                "tag": "a",
            },
        ]
        assert out["descriptor"]["key"] == [["id"]] and out["result"][0]["n"] == "20.00"
        assert out["result"][0]["t"] == FLAT_ROW["t"]
        assert out["result"][1]["t"] == "2026-05-01T00:00:00Z"
        nested, other = discover_and_read(api, "B")
        assert nested == [
            {"items": [{"n": False}, {"n": True}]},
            {"items": [], "n": None},
            {"items": [], "n": ""},
        ]
        assert other["descriptor"]["ordered"] and other["descriptor"]["key"] == []
        for domain, reply, schema in [(A, out, FLAT), (B, other, NESTED)]:
            target = SourceTarget(UUID(reply["resolvedInputs"][0]["target"]["ref"]))
            plan = Plan(outputs=[Output(key=k, path=(k,)) for k in schema["fields"]])
            internal = Sources(db, g.ctx(domain=domain)).evaluate(target, plan)
            assert (
                internal.descriptor.model_dump(mode="json", by_alias=True)
                == reply["descriptor"]
            )
            expected = internal.read.members
            if domain == A:
                expected = [row | {"id": str(row["id"])} for row in expected]
            assert expected == reply["result"]
            with db.transaction() as tx:
                assert tx.execute(
                    "SELECT count(*) FROM service.delivery"
                ).fetchone() == (2,)
                assert tx.execute(
                    "SELECT dependencies FROM service.delivery_input WHERE delivery_id=%s",
                    (reply["deliveryRef"],),
                ).fetchone()[0] == [
                    list(p) for p in sorted(internal.bound.dependencies)
                ]
    with running_server(db.settings, service_app) as api:
        for delivery, domain in [(out, "A"), (other, "B")]:
            detail = get(api, "deliveries/" + delivery["deliveryRef"], domain=domain)
            assert detail["providedMembers"] == len(delivery["result"])
            assert detail["evidence"] == "L0"


def test_known_no_list_and_denials(client, db):
    ref = g.load_batch(client)
    g.grant(
        client, "submission", str(ref), permissions() | {"actions": ["verify_delivery"]}
    )
    assert not get(client, "catalog")["items"]
    body = known(ref, ("name",))
    success = query(client, body)
    assert success["result"] == [{"c0": "first"}, {"c0": "second"}]
    query(client, body | {"projection": []}, 422)
    query(client, body | {"projection": body["projection"] * 2}, 422)
    query(client, body | {"recipient": "other"}, 422)
    query(
        client, body | {"inputs": [body["inputs"][0] | {"revision": str(uuid4())}]}, 409
    )
    query(client, body | {"order": ["unknown"]}, 422)
    query(client, body | {"limit": 1, "requireComplete": True}, 422)
    denied = query(
        client,
        body | {"filter": {"op": "custom", "path": ["internal"], "value": "secret"}},
        422,
    )
    assert denied["location"] == "filter" and "secret" not in str(denied)
    assert (
        client.post(
            "/api/v1/queries", json=body, headers=AUTH | {"Accept": "application/xml"}
        ).status_code
        == 406
    )
    assert (
        client.post(
            "/api/v1/queries",
            content="{}",
            headers=AUTH | {"Content-Type": "text/plain"},
        ).status_code
        == 415
    )
    g.grant(
        client,
        "submission",
        str(ref),
        permissions() | {"recipient": "other"},
        token="viewer",
    )
    assert "query" not in {
        op["operation"]
        for op in get(client, "capabilities", target=ref, token="viewer")["operations"]
    }
    query(client, body, 403, token="viewer")
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (1,)
    empty = query(
        client, body | {"filter": {"op": "eq", "path": ["flag"], "value": "none"}}
    )
    assert not empty["result"] and not empty["truncated"]
    detail = get(client, "deliveries/" + empty["deliveryRef"])
    assert detail["evidence"] == "L0" and detail["providedMembers"] == 0
    limited = query(client, body | {"limit": 1})
    assert limited["truncated"] and limited["coverage"] == "partial"


def test_public_expression_and_current_restriction(client, db):
    from .test_evaluation import ROWS, SCHEMA

    source = g.setup_source(client, descriptor=SCHEMA)
    ref = submit(client, source, ROWS, count=len(ROWS))["submission"]
    fields = [["a"], ["b"], ["n"]]
    g.grant(
        client,
        "submission",
        ref,
        {
            "read": fields + [["flag"]],
            "describe": fields,
            "expression": fields[:2],
            "project": [["n"]],
            "disclose": fields,
            "recipient": "user",
            "filters": [{"path": ["n"], "op": "ge", "value": 9007199254740993}],
            "internal": [{"path": ["flag"], "value": "on"}],
        },
    )

    def discover():
        (entry,) = get(client, "capabilities", target=ref, operation="query")[
            "operations"
        ]
        return entry

    op = discover()
    left, right = op["fields"]["add"]
    (condition,) = op["fields"]["filters"]
    assert condition["value"] == "9007199254740993"
    body = USE | {
        "inputs": op["inputs"],
        "projection": [{"key": "sum", "path": left, "add": right}],
        "filter": condition,
    }
    out = query(client, body)
    assert out["result"] == [{"sum": "1000.000"}, {"sum": None}, {}]
    spec = out["descriptor"]["fields"]["sum"]["value"]
    assert (spec["precision"], spec["scale"]) == (7, 3)
    query(client, known(ref, left), 403)
    with db.transaction() as tx:
        g.record_restriction(
            tx,
            g.ctx("admin"),
            UUID(ref),
            basis="withdraw operand",
            action="expression",
            path=tuple(left),
        )
    assert discover()["fields"]["add"] == [right]
    query(client, body, 403)
    assert query(client, known(ref, ("n",)) | {"distinct": True})["result"] == [
        {"c0": "9007199254740993"}
    ]


def test_cursor_known_value_and_separate_metadata_permission(client, db):
    descriptor = {
        "grain": "row",
        "ordered": True,
        "fields": {
            "v": {
                "label": "private-label",
                "meaning": "private-meaning",
                "value": {"type": "text"},
            }
        },
    }
    source = g.setup_source(client, descriptor=descriptor)
    refs = [
        submit(client, source, [{"v": "ok"}], count=1)["submission"] for _ in range(2)
    ]
    for ref in refs:
        g.grant(client, "submission", ref, {"actions": ["list"]})
    first = get(client, "catalog", limit=1)
    second = get(client, "catalog", cursor=first["nextCursor"], limit=1)
    assert second["nextCursor"] is None
    assert {x["target"]["ref"] for x in first["items"] + second["items"]} == set(refs)
    get(client, "catalog", cursor=first["nextCursor"], purpose="other", status=409)
    assert get(client, "capabilities", token="viewer")["operations"] == []
    assert [o["operation"] for o in get(client, "capabilities")["operations"]] == [
        "catalog",
        "catalog_search",
    ]
    rev = first["items"][0]["revision"]
    g.grant(client, "revision", rev, {"actions": ["describe_revision"]})
    assert (
        get(client, "revisions/" + rev)["definition"]["body"]["descriptor"]["fields"][
            "v"
        ]["label"]
        == "private-label"
    )
    g.grant(
        client,
        "submission",
        refs[0],
        {
            "read": [["v"]],
            "project": [["v"]],
            "disclose": [["v"]],
            "recipient": "viewer",
        },
        token="viewer",
    )
    get(client, "capabilities", target=refs[0], token="viewer", status=404)
    result = query(client, known(refs[0], ("v",)), token="viewer")
    assert result["result"] == [{"c0": "ok"}]
    assert "private-" not in str(result) and rev not in str(result)
    get(client, "deliveries/" + result["deliveryRef"], token="viewer", status=404)
    # 目录游标仅用于续页。普通查询的交付号也不能代替独立保留的结果引用。
    for token, ref in (
        ("user", first["nextCursor"]),
        ("viewer", result["deliveryRef"]),
    ):
        denied = client.post(
            "/api/v1/deliveries",
            headers={"Authorization": "Bearer " + token},
            json=USE | {"kind": "result", "resultRef": ref},
        )
        assert denied.status_code == 404 and denied.json()["reason"] == "not_found"
        assert "X-Delivery-Ref" not in denied.headers and "outputs" not in denied.json()
    with db.transaction() as tx:
        assert tx.execute("SELECT id::text FROM service.handoff").fetchall() == [
            (result["deliveryRef"],)
        ]


def test_catalog_batches_and_receipt_bounds(client, db, monkeypatch):
    from suliu import queries
    from suliu.database import Database
    from suliu.governance import records

    from .test_joint import A_ROWS, permit

    source = g.setup_source(client, A, FLAT)
    submissions = [submit(client, source, A_ROWS, count=2) for _ in range(6)]
    refs = [item["submission"] for item in submissions]
    for ref in refs:
        g.grant(client, "submission", ref, permit([["id"]]))
    for size in (1, 2, 3):
        sample = Database(db.settings)
        entries, cursor = queries.catalog(sample, g.ctx(), None, size)
        assert cursor and len(entries) == size
        assert sample.statements <= 3
    with db.transaction() as tx:
        records.record_restriction(
            tx, g.ctx(), UUID(refs[0]), basis="list test", action="list"
        )
    page = get(client, "catalog", limit=3)
    following = get(client, "catalog", limit=3, cursor=page["nextCursor"])
    assert {x["target"]["ref"] for x in page["items"] + following["items"]} == set(
        refs[1:]
    )
    g.grant(
        client,
        "submission",
        refs[0],
        permit([["id"]])
        | {"actions": ["receipt"], "maxMembers": 1, "recipient": "owner"},
        token="owner",
        purpose="send",
    )
    assert g.receipt(client, submissions[0], purpose="send")["target"] is None
    assert not get(
        client,
        "capabilities",
        target=refs[0],
        operation="query",
        token="owner",
        purpose="send",
    )["operations"]
    assert (
        query(
            client, known(refs[0], ("id",)) | {"purpose": "send"}, 422, token="owner"
        )["reason"]
        == "input_limit"
    )
    checks = []
    pool = client.app.state.pool
    before = pool.get_stats()
    permit_use = records.permits

    def count_check(p, use):
        checks.append(use.action)
        return permit_use(p, use)

    monkeypatch.setattr(records, "permits", count_check)
    query(client, known(refs[1], ("id",)))
    assert checks == ["project"]
    after = pool.get_stats()
    assert after["requests_num"] - before["requests_num"] == 4
    assert after["connections_num"] == before["connections_num"]
    assert after["pool_available"] == after["pool_size"]
