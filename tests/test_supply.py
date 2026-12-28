"""06.3 通过公开协议发现端口，交接按实际输入角色清查。"""

import json
import subprocess
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from suliu import storage
from suliu.revision_usage import retirement_impact

from . import test_adoption as a
from . import test_corrections as corrections
from . import test_evolution as evolution
from . import test_governance as g
from . import test_lineage as l
from . import test_managed as m
from . import test_releases as r
from . import test_representation as rep
from . import test_revision_adoption as revisions
from . import test_service_targets as t
from .test_service import USE, get, query, service_app

base_db = g.db
db = a.db
client = g.client
WINDOW = {"key": "main", "recipient": "owner"}


def permit(api, ref, kind="dataset", domain=g.A):
    return g.grant(
        api,
        kind,
        ref,
        {"actions": [*r.ACTIONS, "withdraw_release"], "releaseRecipients": ["owner"]},
        domain,
        token="viewer",
    )["grant"]


def consumer(api, x, model, kind="dataset", ports=("dataset",)):
    return g.grant(
        api,
        kind,
        x,
        {
            "actions": ["query_supply", "verify_delivery"],
            "recipient": "owner",
            "supply": [
                {"scopeKey": "main", "port": port, "revision": model, "fields": [["v"]]}
                for port in ports
            ],
        },
        token="owner",
    )["grant"]


def publish(api, x, c, prev=None, kind="dataset", ports=None):
    items = [{"port": p, "content": c} for p in ports] if ports else None
    doc = r.prepare(
        api,
        x,
        c,
        prev,
        supply=WINDOW,
        items=items,
        target={"kind": kind, "ref": x, "version": 1} if ports else None,
    )
    return r.choose(api, doc["manifest"]["release"], prev)


def setup(client, db):
    binding, model = a.setup(client, db)
    x, base = a.create(client, model)
    permit(client, x)
    consumer(client, x, model)
    first = r.adopt(client, binding, x, base)
    grant = allow(client, first["source"], x)
    return binding, model, x, base, first, grant


def test_catalog_supply_discovery_is_separate_from_direct_access(client, db):
    _, _, target, _, one, _ = setup(client, db)
    options = {"kind": "dataset", "token": "owner"}
    assert get(client, "catalog/search", **options)["items"] == []
    selected = publish(client, target, one["content"])
    (hit,) = get(client, "catalog/search", q="v", **options)["items"]
    assert hit["selection"] == selected["selection"]
    assert hit["description"]["supply"] and "revision" not in hit
    assert not get(client, "catalog/search", **options, supply=False)["items"]
    args = dict(options, target=target, supply=True, port=hit["port"])
    (column,) = get(client, "catalog/fields", **args, selection=hit["selection"])[
        "items"
    ]
    assert column["path"] == ["v"]
    get(client, "catalog/fields", **options, target=target, status=404)


def allow(api, submission, x):
    return g.grant(
        api,
        "submission",
        submission,
        {
            "actions": ["process"],
            "includeIn": [x],
            "combineIn": [x],
            "read": [["v"]],
            "disclose": [["v"]],
            "recipient": "owner",
        },
        token="owner",
    )["grant"]


def describe(api, x, kind="dataset", status=200, *, domain=g.A):
    return get(
        api,
        "capabilities",
        kind=kind,
        target=x,
        supply=True,
        domain=domain.key,
        status=status,
        token="owner",
    )


def request(api, x, kind="dataset", repeat=False, *, domain=g.A, field_path=None):
    spec = describe(api, x, kind, domain=domain)
    op = next(o for o in spec["operations"] if o["operation"] == "query")
    assert op["outputs"]["shape"] == "independent_ports"
    inputs = op["inputs"]
    if repeat:
        inputs.append(inputs[0] | {"role": "other"})

    def choose_field(item):
        fields = next(
            p["project"]
            for p in op["ports"]
            if p["input"] == item or p["input"]["port"] == item["port"]
        )
        return fields[0] if field_path is None else fields[fields.index(field_path)]

    return {
        "domain": domain.key,
        "purpose": "use",
        "inputs": inputs,
        "projection": [
            {
                "role": i["role"],
                "ordinal": i["ordinal"],
                "key": f"x{n}",
                "path": choose_field(i),
            }
            for n, i in enumerate(inputs)
        ],
    }


def test_direct_publication_and_repeated_role(client, db):
    binding, model, x, base, one, _ = setup(client, db)
    get(client, "capabilities", kind="dataset", target=x, token="owner", status=404)
    describe(client, x, status=404)
    first = publish(client, x, one["content"])
    root = get(client, "capabilities", token="owner")
    options = root["supplies"][0]["description"]
    assert options.pop("operationId") == "getCapabilities"
    assert get(client, "capabilities", token="owner", **options) == describe(client, x)
    body = request(client, x, repeat=True)
    two = r.adopt(client, binding, x, base, "cd", one["selection"])
    allow(client, two["source"], x)
    result = query(client, body, token="owner")
    assert [o["result"] for o in result["outputs"]] == [
        [{"x0": "a"}, {"x0": "b"}],
        [{"x1": "a"}, {"x1": "b"}],
    ]
    assert one["source"] not in str(result)
    receipt = get(client, "deliveries/" + result["deliveryRef"], token="owner")
    assert (
        receipt["supplySelection"] == first["selection"] and receipt["evidence"] == "L0"
    )
    assert (
        receipt["release"] == first["manifest"]["release"]
        and len(receipt["ports"]) == 2
    )
    assert one["content"] not in str(receipt)
    l.authorize(client)
    page = l.trace(client, first["selection"], "supply_selection")
    assert (page["provided"], page["inputs"], page["contributions"]) == (1, 2, 2)
    detail = page["items"][0]
    assert len(detail["supplyInputs"]) == 2 and detail["release"] == receipt["release"]
    assert {
        c["dependencies"][0]["reasons"][0]["output"] for c in detail["contributions"]
    } == {"x0", "x1"}
    assert all(part["receivedAt"] for part in detail["contributions"])
    assert all(port["carriers"] for port in detail["supplyInputs"])
    assert len({p["readDecision"] for p in detail["supplyInputs"]}) == 1
    assert len({p["disclosureDecision"] for p in detail["supplyInputs"]}) == 2
    updated = evolution.revision(client, db, model, a.MODEL)
    evolution.permit(client, model, updated)
    impacts = evolution.collect(client, updated, model)
    assert (
        impacts[result["deliveryRef"]]["confirmed"]
        and impacts[receipt["release"]]["current"]
    )
    publish(client, x, two["content"], first["selection"])
    query(client, body, 409, "owner")
    assert query(client, request(client, x), token="owner")["outputs"][0]["result"] == [
        {"x0": "c"},
        {"x0": "d"},
    ]
    assert get(client, "deliveries/" + result["deliveryRef"], token="owner") == receipt


def independent_fields(client, db, *actions):
    binding, x, base = corrections.setup(client, db)
    permit(client, x)
    seed = corrections.send(
        client,
        binding,
        "append",
        [corrections.row("a"), corrections.row("b")],
        [corrections.identity("a"), corrections.identity("b")],
    )["submission"]
    remove = corrections.send(
        client, binding, "remove", [{}], [corrections.identity("a", 2, 1)]
    )["submission"]
    fields = [["code"], revisions.LABEL]
    for ref, action in ((seed, "append"), (remove, "remove")):
        revisions.permit(client, ref, x, action)
        rights = {
            "actions": ["process"],
            "includeIn": [x],
            "combineIn": [x],
            "read": corrections.FIELDS,
            "corrections": [action],
        }
        g.grant(client, "submission", ref, rights, token="viewer")
        if ref == seed:
            rights.update(recipient="owner", disclose=fields)
        g.grant(client, "submission", ref, rights, token="owner")
    one = a.adopt(client, x, base, a.part(seed))
    two = revisions.adopt(client, x, base, one, remove)
    g.grant(
        client,
        "dataset",
        x,
        {
            "actions": ["query_supply", *actions],
            "recipient": "owner",
            "supply": [
                {
                    "scopeKey": "main",
                    "port": "dataset",
                    "revision": base["modelRevision"],
                    "fields": fields,
                }
            ],
        },
        token="owner",
    )
    selected = publish(client, x, two["content"])
    l.authorize(client)
    body = request(client, x, repeat=True)
    for output, path in zip(body["projection"], fields, strict=True):
        output["path"] = path
    return x, seed, remove, fields, selected, body


def test_independent_fields_share_membership_but_not_value_dependencies(client, db):
    x, seed, remove, fields, selected, body = independent_fields(client, db)
    result = query(client, body, token="owner")
    assert [r["result"] for r in result["outputs"]] == [[{"x0": "b"}], [{"x1": "old"}]]
    page = l.trace(client, remove)
    assert (page["provided"], page["inputs"], page["contributions"]) == (1, 2, 2)
    assert len({p["readDecision"] for p in page["items"][0]["supplyInputs"]}) == 2
    for path in fields:
        assert l.trace(client, seed, scope={"path": path})["inputs"] == 1
    l.stop(client, seed, scope={"path": revisions.LABEL})
    query(client, body, 403, "owner")
    assert len(query(client, request(client, x), token="owner")["outputs"]) == 1
    order = l.stop(client, remove)
    assert l.inventory(client, order)["provided"] == 2
    describe(client, x, status=404)
    r.choose(client, selected["manifest"]["release"], status=404)


def test_shared_inputs_are_paged_by_handoff(client, db):
    x, y, s, other, one, _, _ = m.setup(
        client, db, copy_until=rep.future(45).isoformat()
    )
    content = UUID(one["content"])
    with db.transaction() as tx:
        fixed = rep.assemble(tx, content)
        model = str(fixed.model.revision)
        copy = storage.prepare_copy(
            tx,
            fixed,
            content,
            set(range(4)),
            UUID(one["decision"]),
            rep.future(30),
            order=(3, 1, 0, 2),
        )
        storage.activate_representation(tx, copy)
    processing = {}
    for ref in (s, other):
        g.grant(
            client,
            "submission",
            ref,
            {
                "actions": ["process"],
                "includeIn": [x],
                "combineIn": [x],
                "read": [["v"], ["gate"]],
            },
            token="viewer",
            purpose="serve",
        )
        processing[ref] = g.grant(
            client,
            "submission",
            ref,
            {
                "actions": ["process"],
                "includeIn": [x],
                "combineIn": [x],
                "read": [["v"], ["gate"]],
                "internal": [m.QUALIFIER] if ref == other else [],
                "disclose": [["v"]],
                "recipient": "owner",
            },
            purpose="serve",
            token="owner",
        )
    g.grant(
        client,
        "dataset",
        x,
        {"actions": r.ACTIONS, "releaseRecipients": ["owner"]},
        token="viewer",
        purpose="serve",
    )
    g.grant(
        client,
        "dataset",
        x,
        {
            "actions": ["query_supply"],
            "recipient": "owner",
            "supply": [
                {
                    "scopeKey": "main",
                    "port": "dataset",
                    "revision": model,
                    "fields": [["v"]],
                }
            ],
        },
        token="owner",
        purpose="serve",
    )
    doc = r.prepare(
        client,
        x,
        one["content"],
        supply=WINDOW,
        purpose="serve",
        representation=str(copy.id),
        retainUntil=rep.future(10).isoformat(),
    )
    release = doc["manifest"]["release"]
    r.post(
        client,
        f"releases/{release}/selections",
        {"purpose": "serve", "expectedSelection": None, "approval": "yes"},
        token="viewer",
        status=201,
    )
    spec = get(
        client,
        "capabilities",
        token="owner",
        kind="dataset",
        target=x,
        supply=True,
        purpose="serve",
    )
    assert "gate" not in str(spec)
    i = spec["operations"][0]["inputs"][0]
    body = {
        "domain": "A",
        "purpose": "serve",
        "inputs": [i, i | {"role": "also"}],
        "projection": [
            {"key": role, "role": role, "ordinal": 0, "path": ["v"]}
            for role in [i["role"], "also"]
        ],
    }
    refs = set()
    for _ in range(2):
        delivered = query(client, body, token="owner")
        assert [
            sorted(row[p["key"]] for row in output["result"])
            for p, output in zip(body["projection"], delivered["outputs"], strict=True)
        ] == [list("abbd")] * 2
        refs.add(delivered["deliveryRef"])
        page = l.trace(client, release, "release", limit=1)
        assert (page["provided"], page["inputs"], page["contributions"]) == (
            len(refs),
            2 * len(refs),
            4 * len(refs),
        )
    second = l.trace(client, release, "release", limit=1, after=page["nextAfter"])
    assert (
        not second["nextAfter"]
        and {p["items"][0]["deliveryRef"] for p in (page, second)} == refs
    )
    for row in (page["items"][0], second["items"][0]):
        assert len(row["supplyInputs"]) == 2 and len(row["contributions"]) == 4
        assert all(i["carriers"] == [str(copy.id)] for i in row["supplyInputs"])
        for c in row["contributions"]:
            assert (["gate"] in [d["path"] for d in c["dependencies"]]) == (
                c["submission"] == other
            )
    assert l.trace(client, s, scope={"path": ["gate"]})["matched"] == 0
    assert l.trace(client, other, scope={"path": ["gate"]})["matched"] == 2
    # 固定表示不可用时不得退回原件，恢复后也不能绕过第二个来源的处理资格。
    with db.transaction() as tx:
        tx.execute(
            "UPDATE storage.representation SET layout='offline' WHERE id=%s", (copy.id,)
        )
    assert query(client, body, 409, "owner")["reason"] == "representation_unavailable"
    with db.transaction() as tx:
        tx.execute(
            "UPDATE storage.representation SET layout='jsonb-v1' WHERE id=%s",
            (copy.id,),
        )
    g.change(client, processing[other]["grant"], None)
    query(client, body, 403, "owner")
    assert l.trace(client, release, "release")["provided"] == 2
    assert query(client, m.request(client, y), token="viewer")["result"] == [
        {"out": "b"}
    ]


@pytest.mark.parametrize("switch", [True, False])
def test_changes_before_send(client, db, monkeypatch, switch):
    binding, _, x, base, one, grant = setup(client, db)
    first = publish(client, x, one["content"])
    body = request(client, x, repeat=True)
    two = r.adopt(client, binding, x, base, "cd", one["selection"])
    allow(client, two["source"], x)
    l.authorize(client)
    send_json = JSONResponse.__call__
    refs = []

    async def change(self, scope, receive, send):
        if not self.headers.get("X-Delivery-Ref"):
            return await send_json(self, scope, receive, send)
        refs.append(self.headers["X-Delivery-Ref"])
        pending = await run_in_threadpool(l.trace, officer, refs[-1], "delivery")
        assert pending["unconfirmed"] == 1 and pending["provided"] == 0
        if switch:
            await run_in_threadpool(
                publish, officer, x, two["content"], first["selection"]
            )
            return await send_json(self, scope, receive, send)
        await send(
            {"type": "http.response.start", "status": 200, "headers": self.raw_headers}
        )
        await run_in_threadpool(g.change, officer, grant, None)
        await send({"type": "http.response.body", "body": self.body})

    with (
        g.TestClient(service_app(db.settings)) as officer,
        monkeypatch.context() as patch,
    ):
        patch.setattr(JSONResponse, "__call__", change)
        if switch:
            query(client, body, 404, "owner")
        else:
            with pytest.raises(ConnectionError, match="delivery stopped"):
                query(client, body, token="owner")
    status = get(client, "deliveries/" + refs[0], token="owner")
    assert (
        status["supplySelection"] == first["selection"] and status["evidence"] is None
    )
    assert status["observation"] == ("not_started" if switch else "headers_only")
    if switch:
        assert query(client, request(client, x), token="owner")["outputs"][0]["result"][
            0
        ] == {"x0": "c"}


def test_mapped_product_isolates_each_port(client, db, monkeypatch):
    binding, model, x, _, base = t.prepare(client, db)
    permit(client, x)
    one = r.adopt(client, binding, x, base)
    allow(client, one["source"], x)
    remote, (_, y, other, two) = t.source(client, t.B)
    t.grant(client, "dataset", y, "bind_asset", domain=t.B)
    permit(client, y, domain=t.B)
    for token in ("viewer", "owner"):
        rights = {
            "actions": ["process"],
            "read": corrections.FIELDS,
            "includeIn": [y],
            "corrections": ["append"],
        }
        if token == "owner":
            rights.update(disclose=[["code"]], recipient="owner")
        g.grant(client, "submission", remote["submission"], rights, t.B, token=token)
    data = t.m.mapping((model, other["modelRevision"]))
    body = data["draft"]["body"]
    for side in ("source", "target"):
        body[side]["grain"] = "entry"
    body.update(
        direction="both",
        purposes=["use"],
        scopeKey="main",
        validFrom="2020-01-01T00:00:00Z",
        validUntil=None,
        fields=[{"source": ["v"], "target": ["code"], "relation": "equivalent"}],
    )
    rev = t.m.register(client, data)["revision"]
    t.grant(client, "revision", rev, "bind")
    g.grant(client, "revision", rev, {"actions": ["compare"]}, token="viewer")
    ports = ("local", "remote")
    value = t.terms(t.service(client, model, ports=ports), x)
    value["scopes"] = [
        {"purpose": "use", "recipient": "owner", "validFrom": "2020-01-01T00:00:00Z"}
    ]
    value["bindings"] = [
        {"port": "local", "source": {"kind": "dataset", "ref": x}},
        {"port": "remote", "source": {"kind": "dataset", "ref": y}, "mapping": rev},
    ]
    product = t.call(client, "products", serviceKey="across", commitment=value)[
        "product"
    ]
    permit(client, product, "product")
    consumer(client, product, model, "product", ports)
    target = {"kind": "product", "ref": product, "version": 1}
    items = [
        {"port": "local", "content": one["content"]},
        {"port": "remote", "content": two["content"]},
    ]
    conflict = r.prepare(
        client,
        product,
        None,
        target=target,
        supply=WINDOW | {"key": "other"},
        items=items,
        status=409,
    )
    assert conflict["reason"] == "scope_conflict"
    doc = r.prepare(client, product, None, target=target, supply=WINDOW, items=items)
    r.choose(client, doc["manifest"]["release"])
    local = request(client, product, "product")
    assert [i["port"] for i in local["inputs"]] == ["local"]
    catalog = get(client, "catalog/search", token="owner", kind="product")
    assert [hit["port"] for hit in catalog["items"]] == ["local"]
    proof = g.grant(
        client, "revision", rev, {"actions": ["use_mapping"]}, token="owner"
    )["grant"]
    both = request(client, product, "product")
    catalog = get(client, "catalog/search", token="owner", kind="product")
    assert {hit["port"] for hit in catalog["items"]} == {"local", "remote"}
    assert "code" not in str(catalog) and y not in str(catalog)
    fields = get(
        client,
        "catalog/fields",
        token="owner",
        kind="product",
        target=product,
        supply=True,
        port="remote",
    )
    assert [c["path"] for c in fields["items"]] == [["v"]]
    assert "code" not in str(fields)
    result = query(client, both, token="owner")
    assert len(result["outputs"]) == 2 and result["outputs"][1]["result"] == [
        {"x1": "v"},
        {"x1": "v"},
    ]
    assert "code" not in str(result["outputs"]) and y not in str(result)
    l.authorize(client)
    l.trace(client, rev, "mapping", status=422)
    trace = l.trace(client, rev, "mapping", granularity="supply")
    assert (
        trace["provided"] == 1
        and trace["items"][0]["supplyInputs"][0]["mapping"] == rev
    )
    assert trace["items"][0]["supplyInputs"][0]["mappingGrant"] == proof
    # 只使用映射端，调用者自行指定角色。公开读方与底层内容模型分别追溯。
    remote_only = both | {
        "inputs": [both["inputs"][1] | {"role": "chosen", "ordinal": 7}],
        "projection": [both["projection"][1] | {"role": "chosen", "ordinal": 7}],
    }
    sent = query(client, remote_only, token="owner")
    updated = evolution.revision(client, db, model, a.MODEL)
    evolution.permit(client, model, updated)
    impacts = evolution.collect(client, updated, model)
    actual = impacts[sent["deliveryRef"]]
    assert actual["confirmed"] and actual["status"] == "unknown"
    assert [d["reason"] for d in actual["differences"]] == ["coverage"]
    assert {"action": "read", "path": ["v"]} in actual["operations"]
    assert "code" not in str(actual) and two["content"] not in str(actual)
    with db.transaction() as tx:
        assert retirement_impact(tx, UUID(model)).confirmed == 2
    g.change(client, proof, None)
    query(client, both, 404, "owner")
    assert request(client, product, "product") == local
    scans = []
    original = storage.open_relation

    def inspect(tx, fixed, *args, **kwargs):
        scans.append(str(fixed.content))
        return original(tx, fixed, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "open_relation", inspect)
        assert len(query(client, local, token="owner")["outputs"]) == 1
    assert scans == [one["content"]]
    g.grant(client, "revision", rev, {"actions": ["use_mapping"]}, token="owner")
    l.stop(client, rev, kind="mapping")
    query(client, both, 404, "owner")
    assert request(client, product, "product") == local


def workbench(api, domain, x, content, expected, selection=None, field_path=None):
    run = subprocess.run(
        ["node", str(Path(__file__).parents[1] / "workbench/tests/supply.cjs")],
        input=json.dumps(
            {
                "base": str(api.base_url).rstrip("/"),
                "x": x,
                "content": content,
                "expected": expected,
                "selection": selection,
                "fieldPath": field_path,
                "domain": domain.key,
            }
        ),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=75,
    )
    assert run.returncode == 0, run.stderr
    return run.stdout.strip()


def test_supply_workbench_and_restart(db):
    with m.running_server(db.settings, service_app) as api:
        _, _, x, _, one, _ = setup(api, db)
        l.authorize(api)
        delivery = workbench(api, g.A, x, one["content"], ["a", "b"])
    with m.running_server(db.settings, service_app) as api:
        receipt = get(api, "deliveries/" + delivery, token="owner")
        assert receipt["evidence"] == "L0" and len(receipt["ports"]) == 2
        describe(api, x, status=404)
        assert l.trace(api, receipt["release"], "release")["provided"] == 1


def test_asset_slots_and_denials_are_atomic(client, db):
    binding, model, x, _, base = t.prepare(client, db)
    permit(client, x)
    first = r.adopt(client, binding, x, base)
    allow(client, first["source"], x)
    asset = t.call(
        client, "assets", assetKey="double", composition=t.composition(x, x)
    )["asset"]
    permit(client, asset, "asset")
    consumer(client, asset, model, "asset", ("one", "two"))
    publish(client, asset, first["content"], kind="asset", ports=("one", "two"))
    ports = get(client, "catalog/search", kind="asset", token="owner")["items"]
    assert {p["port"] for p in ports} == {"one", "two"}
    get(
        client,
        "catalog/fields",
        kind="asset",
        target=asset,
        supply=True,
        token="owner",
        status=422,
    )
    body = request(client, asset, "asset")
    left, right = body["projection"]
    query(
        client,
        body | {"projection": [left, right | {"key": left["key"]}]},
        422,
        "owner",
    )
    query(client, body | {"projection": [left, right | {"ordinal": 5}]}, 422, "owner")
    query(
        client,
        body | {"projection": [left, right | {"path": ["hidden"]}]},
        404,
        "owner",
    )
    query(client, body, 404, "viewer")
    with db.transaction() as tx:
        assert not tx.execute("SELECT FROM service.handoff").fetchone()
        tx.execute(
            "ALTER TABLE service.delivery ADD CONSTRAINT deny_confirmation CHECK(false)"
        )
    single = body | {"inputs": body["inputs"][1:], "projection": [right]}
    result = query(client, single, token="owner")
    row = get(client, "deliveries/" + result["deliveryRef"], token="owner")
    assert row["evidence"] is None and row["observation"] == "unconfirmed"
    l.authorize(client)
    page = l.trace(client, result["deliveryRef"], "delivery")
    assert page["unconfirmed"] == 1 and page["inputs"] == 1
    assert page["items"][0]["supplyInputs"][0]["port"] == "two"


@pytest.mark.parametrize("condition_on_target", [False, True])
def test_delegation_only_and_hidden_field_withdrawal(client, db, condition_on_target):
    binding, model = a.setup(
        client,
        db,
        a.MODEL | {"fields": {k: {"value": {"type": "text"}} for k in ("v", "gate")}},
    )
    x, base = a.create(client, model)
    permit(client, x)
    sub = m.submit(
        client,
        binding,
        [{"v": "ok", "gate": "open"}, {"v": "secret", "gate": "closed"}],
        count=2,
    )["submission"]
    for who in ("user", "viewer"):
        g.grant(
            client,
            "submission",
            sub,
            {"actions": ["process"], "read": [["v"], ["gate"]], "includeIn": [x]},
            token=who,
        )
    one = a.adopt(client, x, base, a.part(sub))
    g.grant(
        client,
        "submission",
        sub,
        {
            "actions": ["process"],
            "read": [["v"], ["gate"]],
            "includeIn": [x],
            "internal": [] if condition_on_target else [m.QUALIFIER],
            "disclose": [["v"]],
            "recipient": "owner",
        },
        token="agent",
    )
    g.grant(
        client,
        "dataset",
        x,
        {
            "actions": ["query_supply", "verify_delivery"],
            "recipient": "owner",
            **(
                {
                    "read": [["v"], ["gate"]],
                    "project": [["v"]],
                    "describe": [["v"]],
                    "disclose": [["v"]],
                    "internal": [m.QUALIFIER],
                }
                if condition_on_target
                else {}
            ),
            "processor": {
                "subject": "user",
                "actor": "bot",
                "delegation": "agent",
                "role": "member",
            },
            "supply": [
                {
                    "scopeKey": "main",
                    "port": "dataset",
                    "revision": model,
                    "fields": [["v"]],
                }
            ],
        },
        token="owner",
    )
    publish(client, x, one["content"])
    spec = describe(client, x)
    assert "gate" not in str(spec)
    body = request(client, x)
    result = query(client, body, token="owner")
    assert result["outputs"][0]["result"] == [{"x0": "ok"}] and "gate" not in str(
        result
    )
    get(client, "capabilities", target=sub, token="owner", status=404)
    get(client, "deliveries/" + result["deliveryRef"], token="viewer", status=404)
    l.authorize(client)
    detail = l.trace(client, sub, scope={"path": ["gate"]})["items"][0]
    (condition,) = detail["contributions"][0]["dependencies"]
    assert condition["reasons"] == [
        {"operation": "internal_filter", "op": m.QUALIFIER.get("op", "eq")}
    ]
    if condition_on_target:
        direct = USE | {
            "inputs": [
                {
                    "target": {"kind": "dataset", "ref": x},
                    "role": "dataset",
                    "ordinal": 0,
                }
            ],
            "projection": [{"key": "x0", "path": ["v"]}],
        }
        assert (
            query(client, direct, token="owner")["result"]
            == result["outputs"][0]["result"]
        )
    order = l.stop(client, sub, scope={"path": ["gate"]})
    assert l.inventory(client, order)["provided"] == 1 + condition_on_target
    describe(client, x, status=404)
    query(client, body, 403, "owner")
    assert (
        get(client, "deliveries/" + result["deliveryRef"], token="owner")["evidence"]
        == "L0"
    )
