"""独立 HTTP 消费程序仅接收外部身份、已知引用和契约，操作地址从本次 OpenAPI 解析。"""

from datetime import UTC, datetime, timedelta

from . import test_lineage as lineage
from . import test_supply as supply
from . import test_virtual as virtual
from .public_client import PublicClient, decode_rows, equivalent
from .test_postgres import running_server
from .test_service import service_app

base_db = virtual.base_db
db = virtual.db
client = virtual.client


def public_journey(api, domain, source, revision, dataset, requirement, model):
    consumer = PublicClient(
        api,
        domain=domain,
        credentials={k: k for k in ("user", "owner", "viewer")},
        scope=["definition"],
    )
    call = consumer.call

    def advertised(document, action):
        return next(o for o in document["operations"] if o["operation"] == action)

    actions = call("getCapabilities")
    description = call("getCapabilities", target=source)
    definition = call(
        consumer.binding(actions, "call", "describeCalculation"),
        route={"rev": revision},
    )
    (outlet,) = definition["outputs"]
    (slot,) = outlet["inputs"]
    assert not outlet["parameters"]
    assert all(
        path in advertised(description, "query")["fields"]["project"]
        for path in slot["paths"]
    )
    target = advertised(description, "query")["inputs"][0]["target"]
    inputs = [{"source": slot["source"], "target": target}]
    expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    evaluation = {
        "revision": definition["revision"],
        "inputs": inputs,
        "outputs": [{"key": outlet["key"], "mode": "reference", "expiresAt": expires}],
    }
    saved = call(consumer.binding(actions, "call", "evaluate"), evaluation=evaluation)
    assert not saved.get("deliveryRef")
    result = consumer.remember("retained", saved, "outputs", 0, "resultRef")
    cap = call("getCapabilities", resultRef=consumer.symbols["retained"])
    only_query = call("getCapabilities", resultRef=result, operation="query")
    assert only_query["operations"] == [advertised(cap, "query")]
    query = advertised(cap, "query")
    (claim,) = query["inputs"]
    query_ref = consumer.binding(cap, "query", "query", kind=claim["kind"])
    before = call(query_ref, **claim)
    assert equivalent(
        decode_rows(before["outputs"][0]), [{"v": "u"}, {"v": "z"}], ordered=True
    )
    assert (
        call("verifyDelivery", route={"id": before["deliveryRef"]})["providedMembers"]
        == 2
    )
    adoption = consumer.binding(cap, "adopt", "adoptDataset")
    adopted = call(
        adoption,
        route={"id": dataset},
        candidate={
            "requirement": requirement,
            "modelRevision": model,
            "expectedSelection": None,
            "resultRef": result,
            "basis": "declared",
        },
        status=201,
    )
    inspected = call(
        "inspectAdoption",
        route={"id": dataset},
        requirement=requirement,
        resultRef=result,
    )
    assert inspected["selection"] == adopted["selection"]
    candidate = call(
        "prepareRelease",
        identity="viewer",
        candidate={
            "target": {"kind": "dataset", "ref": dataset},
            "expectedSelection": None,
            "supply": {"key": "main", "recipient": "owner"},
            "items": [{"content": adopted["content"]}],
        },
        status=201,
    )
    release = candidate["manifest"]["release"]
    selected = call(
        "selectRelease",
        route={"id": release},
        identity="viewer",
        approval="agreed",
        expectedSelection=None,
        quality={},
        status=201,
    )
    root = call("getCapabilities", identity="owner")
    details = next(t["description"] for t in root["supplies"] if t["ref"] == dataset)
    spec = call(details.pop("operationId"), identity="owner", **details)
    contract = advertised(spec, "query")
    (item,) = contract["inputs"]
    port = next(p for p in contract["ports"] if p["input"] == item)
    body = {
        "inputs": contract["inputs"],
        "projection": [
            {
                "role": item["role"],
                "ordinal": item["ordinal"],
                "key": "out",
                "path": port["project"][0],
            }
        ],
    }
    invoke = consumer.binding(spec, "query", "query")
    supplied = call(invoke, identity="owner", **body)
    assert equivalent(
        decode_rows(supplied["outputs"][0]), [{"out": "u"}, {"out": "z"}], ordered=True
    )
    ref = consumer.remember("delivery", supplied, "deliveryRef")
    receipt = call("verifyDelivery", route={"id": ref}, identity="owner")
    assert (
        receipt["supplySelection"] == selected["selection"]
        and receipt["providedMembers"] == 2
    )
    trace = call(
        "trace",
        identity="viewer",
        purpose="govern",
        direction="backward",
        granularity="member",
        start={"target": {"kind": "delivery", "ref": ref}, "scope": {}},
    )
    assert trace["items"][0]["deliveryRef"] == ref
    order = call(
        "withdraw",
        identity="viewer",
        purpose="govern",
        instruction={
            "target": {"kind": "submission", "ref": source},
            "scope": {},
            "action": "stop_use",
            "instructionRef": "authority",
            "issuedAt": datetime.now(UTC).isoformat(),
        },
        status=201,
    )
    impacted = call(
        "readWithdrawal",
        identity="viewer",
        purpose="govern",
        route={"id": order["withdrawalRef"]},
    )
    assert {v["deliveryRef"] for v in impacted["items"]} == {ref, before["deliveryRef"]}
    call(invoke, identity="owner", status=403, **body)
    call(query_ref, status=403, **claim)
    assert call("verifyDelivery", route={"id": ref}, identity="owner") == receipt
    assert b"Bearer " not in consumer.snapshot()
    return result, adopted["content"], (ref, before["deliveryRef"])


def test_openapi_calculation_journey_without_catalog(client, db):
    _, model, request, target, _, _ = virtual.start(client, db, publish=True)
    source = request["inputs"][0]["target"]["ref"]
    supply.consumer(client, target["dataset"], model)
    lineage.authorize(client)
    with running_server(db.settings, service_app) as api:
        result, content, receipts = public_journey(
            api,
            "A",
            source,
            request["revision"],
            target["dataset"],
            target["requirement"],
            model,
        )
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT count(*) FROM computation.production p
             JOIN computation.production_input i ON p.ref=i.production_id
             WHERE p.content_id=%s AND i.result_id=%s""",
            (content, result),
        ).fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (
            len(receipts),
        )


def test_public_client_keeps_both_dataset_and_content_path_parameters(client, db):
    import json

    from . import test_managed as managed

    x, y, _, _, selection, *_ = managed.setup(client, db)
    with running_server(db.settings, service_app) as api:
        client = PublicClient(api, domain="A", credentials={"reader": "viewer"})
        client.remember("chosen", selection, "content")
        route = {"id": x, "rev": client.symbols["chosen"]}
        first = client.call("readDatasetRevision", route=route, identity="reader")
        assert first["target"]["ref"] == selection["content"]
        assert first["target"]["dataset"] == x
        route["id"] = y
        client.call("readDatasetRevision", route=route, identity="reader", status=404)
    frozen = json.loads(client.snapshot())
    assert [a["status"] for a in frozen["observations"]] == [200, 404]
    assert frozen["observations"][0]["path"].endswith(
        "/datasets/" + x + "/revisions/" + selection["content"]
    )
    assert frozen["symbols"] == {"chosen": selection["content"]}


def test_decode_keeps_decimal_scale_repetitions_and_absence():
    from decimal import Decimal

    nested = {
        "type": "array",
        "items": {
            "type": "object",
            "fields": {
                "amount": {"value": {"type": "decimal", "precision": 12, "scale": 2}},
                "flag": {"value": {"type": "boolean"}},
            },
        },
    }
    descriptor = {
        "fields": {
            "n": {"value": {"type": "integer"}},
            "l.r": {"value": nested},
        }
    }
    rows = [
        {
            "n": "9007199254740993",
            "l.r": [{"amount": "1.20", "flag": True}, {}, {"amount": None}],
        },
        {"l.r": []},
    ]
    observed = decode_rows({"descriptor": descriptor, "rows": [*rows, rows[0]]})
    sample = {
        "n": 9007199254740993,
        "l.r": [{"amount": Decimal("1.20"), "flag": True}, {}, {"amount": None}],
    }
    expected = [sample, sample, {"l.r": []}]
    assert equivalent(observed, expected, ordered=False)
    assert not equivalent(observed, expected, ordered=True)
    assert not equivalent(observed, expected[1:], ordered=False)
    sample["l.r"][0]["amount"] = Decimal("1.2")
    assert not equivalent(observed, expected, ordered=False)


def test_documented_request_as_evaluation_and_as_inline_query(client, db):
    import json
    from pathlib import Path

    from . import test_derived_adoption as adopted

    original, _, _ = adopted.scenario(client, db)
    adopted.permit_transform(client, db)
    doc = (Path(__file__).resolve().parents[1] / "docs/computation.md").read_text(
        encoding="utf8"
    )
    snippet = json.loads(doc.split("```json", 1)[1].split("```", 1)[0])
    snippet["evaluation"]["inputs"][0]["target"] = original["inputs"][0]["target"]
    with running_server(db.settings, service_app) as api:
        consumer = PublicClient(
            api, domain=snippet["domain"], credentials={"user": "user"}
        )
        abilities = consumer.call("getCapabilities")
        direct = consumer.call(
            consumer.binding(abilities, "evaluate", "evaluate"), **snippet
        )
        inline = consumer.binding(abilities, "evaluate", kind="calculation")
        through_query = consumer.call(inline, kind="calculation", **snippet)
        assert direct["deliveryRef"] != through_query["deliveryRef"]
        for response in (direct, through_query):
            (port,) = response["outputs"]
            assert port["key"] == "out"
            assert decode_rows(port) == [{"value": "a"}, {"value": "b"}]
