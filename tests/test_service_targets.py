"""06.1 目标登记与承诺独立于内容采用、正式供应和真实交接。"""

from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

from suliu import managed, storage
from suliu.model.targets import Content
from suliu.service import products

from . import test_adoption as a
from . import test_governance as g
from . import test_lineage as l
from . import test_mapping as m
from . import test_retirement as retire
from .test_history import stamp
from .test_identity import source
from .test_registry import A, B, draft, post
from .test_service import get, known, query

db = g.db
client = g.client
WHO = {"token": "viewer", "purpose": "define"}


def call(api, path, status=201, **params):
    return post(
        api, path, {"purpose": "define"} | params, token="viewer", status=status
    )


def grant(api, kind, ref, *actions, domain=A):
    return g.grant(api, kind, ref, {"actions": actions}, domain, **WHO)["grant"]


def prepare(api, db):
    binding, model = a.setup(api, db)
    x, base = a.create(api, model)
    y, _ = a.create(api, model, "Y")
    grant(api, "domain", None, "register_asset", "register_product")
    for dataset in (x, y):
        grant(api, "dataset", dataset, "bind_asset")
    return binding, model, x, y, base


def composition(x, y):
    return {
        "responsible": "team",
        "maintenanceBasis": "managed-together",
        "members": [
            {"dataset": x, "role": "entry", "ordinal": 0, "port": "one"},
            {"dataset": y, "role": "entry", "ordinal": 1, "port": "two"},
        ],
    }


def contract(model, ports=("out",)):
    data = draft({})
    data["draft"]["body"] = {
        "kind": "service_contract",
        "ports": [
            {
                "port": port,
                "role": "input",
                "ordinal": i,
                "modelRevision": model,
                "fields": [["v"]],
            }
            for i, port in enumerate(ports)
        ],
    }
    return data


def service(api, model, **kwargs):
    ref = m.register(api, contract(model, **kwargs))["revision"]
    grant(api, "revision", ref, "bind")
    return ref


def terms(contract, x):
    return {
        "responsible": "team",
        "contractRevision": contract,
        "succession": "review",
        "exitCondition": "notice",
        "scopes": [
            {
                "purpose": "use",
                "recipient": "client",
                "validFrom": stamp(0),
                "validUntil": stamp(50),
            }
        ],
        "bindings": [{"port": "out", "source": {"kind": "dataset", "ref": x}}],
    }


def test_dataset_direct_no_wrappers_and_service_independent_of_adoption(client, db):
    binding, model, x, _, base = prepare(client, db)
    s = a.submit_values(client, binding, "abc")
    a.permit(client, s, x)
    first = a.adopt(client, x, base, a.part(s))
    target = Content(kind="content", ref=first["content"], dataset=x)
    with db.transaction() as tx:
        actual, inputs, parts, _ = managed.identify(tx, g.ctx(), target)
        assert actual.revision == UUID(model) and inputs[0].content == UUID(
            first["content"]
        )
        assert parts[target.ref][0].submission == UUID(s)
        assert tx.execute(
            "SELECT (SELECT count(*) FROM storage.asset),(SELECT count(*) FROM service.product)"
        ).fetchone() == (0, 0)
    rev = service(client, model)
    value = terms(rev, x)
    result = call(client, "products", serviceKey="direct", commitment=value)
    assert result["version"] == 1 and not result["exited"]
    call(client, "products", 409, serviceKey="direct", commitment=value)
    other = call(client, "products", serviceKey="also", commitment=value)
    assert other["product"] != result["product"]
    next_source = a.submit_values(client, binding, "cd")
    a.permit(client, next_source, x)
    second = a.adopt(
        client, x, base | {"expectedSelection": first["selection"]}, a.part(next_source)
    )
    with db.transaction() as tx:
        assert storage.heads(tx, UUID(x))[""].content == UUID(second["content"])
        assert managed.identify(tx, g.ctx(), target)[1] == inputs
        assert products.service_version(tx, UUID(result["product"]), 1).bindings[
            0
        ].source.ref == UUID(x)
        assert tx.execute(
            "SELECT (SELECT count(*) FROM storage.asset),(SELECT count(*) FROM service.product_version),(SELECT count(*) FROM service.handoff)"
        ).fetchone() == (0, 2, 0)
    g.grant(
        client,
        "submission",
        s,
        {
            "read": [["v"]],
            "describe": [["v"]],
            "project": [["v"]],
            "disclose": [["v"]],
            "recipient": "viewer",
        },
        token="viewer",
    )
    direct = query(client, known(s, ("v",)), token="viewer")
    assert direct["result"] == [{"c0": c} for c in "abc"]
    assert direct["deliveryRef"]


def test_independent_composition_and_product_keep_explicit_versions(client, db):
    _, model, x, y, _ = prepare(client, db)
    initial = composition(x, x)
    asset = call(client, "assets", assetKey="pair", composition=initial)["asset"]
    grant(client, "asset", asset, "manage_asset", "bind_asset")
    rev = service(client, model, ports=("left", "right"))
    value = terms(rev, x)
    value["bindings"] = [
        {
            "port": p,
            "source": {"kind": "asset", "ref": asset, "version": 1, "port": source},
        }
        for p, source in [("left", "one"), ("right", "two")]
    ]
    product = call(client, "products", serviceKey="pair", commitment=value)["product"]
    grant(client, "product", product, "manage_product")
    ops = {
        item["operation"]: item["bindings"][0]["operationId"]
        for item in get(client, "capabilities", **WHO)["operations"]
    }
    assert ops == {
        "register_asset": "registerAsset",
        "register_product": "registerProduct",
        "manage_asset": "changeDataset",
        "manage_product": "changeProduct",
    }
    path = f"targets/{asset}/changes"
    change = {"kind": "asset", "action": "replace_members", "expectedVersion": 1}
    assert (
        call(client, path, 409, **change, composition=initial)["reason"]
        == "unchanged_version"
    )
    second = call(client, path, 200, **change, composition=composition(x, y))
    assert second["version"] == 2
    assert (
        call(client, path, 409, **change, composition=initial)["reason"]
        == "version_conflict"
    )
    with db.transaction() as tx:
        assert storage.composition_version(tx, UUID(asset), 1).members[
            1
        ].dataset == UUID(x)
        assert storage.composition_version(tx, UUID(asset), 2).members[
            1
        ].dataset == UUID(y)
        assert (
            products.service_version(tx, UUID(product), 1).bindings[1].source.version
            == 1
        )
        assert tx.execute(
            "SELECT role,ordinal FROM model.binding WHERE revision_id=%s AND direction='output' ORDER BY ordinal",
            (rev,),
        ).fetchall() == [("input", 0), ("input", 1)]
    change_product = f"products/{product}/changes"
    assert (
        call(
            client,
            change_product,
            409,
            action="revise",
            expectedVersion=1,
            commitment=value | {"bindings": value["bindings"][::-1]},
        )["reason"]
        == "unchanged_version"
    )
    for b in value["bindings"]:
        b["source"]["version"] = 2
    assert (
        call(
            client,
            change_product,
            200,
            action="revise",
            expectedVersion=1,
            commitment=value,
        )["version"]
        == 2
    )
    assert call(
        client, path, 200, kind="asset", action="stop", expectedVersion=2, basis="end"
    )["stopped"]
    assert (
        call(client, "products", 409, serviceKey="new", commitment=value)["reason"]
        == "target_stopped"
    )
    assert (
        call(
            client, change_product, 409, action="exit", expectedVersion=1, basis="out"
        )["reason"]
        == "version_conflict"
    )
    assert call(
        client, change_product, 200, action="exit", expectedVersion=2, basis="out"
    )["exited"]
    with db.transaction() as tx:
        assert (
            products.service_version(tx, UUID(product), 2).bindings[0].source.version
            == 2
        )
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)


def test_contract_scope_kind_binding_and_retirement(client, db):
    binding, model, x, _, _ = prepare(client, db)
    bad = contract(model)
    bad["draft"]["body"]["ports"][0]["fields"] = [["unknown"]]
    assert m.register(client, bad, status=422)["reason"] == "invalid_definition"
    repeated = contract(model, ("out", "out"))
    m.register(client, repeated, status=422)
    value = terms(binding["contractRevision"], x)
    grant(client, "revision", binding["contractRevision"], "bind")
    assert (
        call(client, "products", 422, serviceKey="test", commitment=value)["reason"]
        == "service_contract_required"
    )
    pending = m.register(client, contract(model), sign=False)
    rev = pending["revision"]
    grant(client, "revision", rev, "bind")
    value = terms(rev, x)
    call(client, "products", 422, serviceKey="test", commitment=value)
    m.issue(client, pending)
    wrong = value | {
        "bindings": [{"port": "hidden", "source": {"kind": "dataset", "ref": x}}]
    }
    assert (
        call(client, "products", 422, serviceKey="test", commitment=wrong)["reason"]
        == "port_mismatch"
    )
    call(
        client,
        "products",
        422,
        serviceKey="test",
        commitment=value | {"scopes": value["scopes"] * 2},
    )
    product = call(client, "products", 201, serviceKey="test", commitment=value)[
        "product"
    ]
    retire.permit(client, rev)

    l.authorize(client)
    impact = retire.decide(client, rev, appliesTo="binding")["impact"]
    assert impact["products"] == 1 and impact["items"][0]["ref"] == product
    assert impact["items"][0]["serviceVersion"] == 1
    assert retire.decide(client, rev, "retire")["outcome"] == "blocked"
    assert (
        call(client, "products", 409, serviceKey="blocked", commitment=value)["reason"]
        == "adoption_stopped"
    )
    grant(client, "product", product, "manage_product")
    call(
        client,
        f"products/{product}/changes",
        200,
        action="exit",
        expectedVersion=1,
        basis="done",
    )
    assert retire.decide(client, rev, "retire")["outcome"] == "recorded"
    assert (
        call(client, "products", 409, serviceKey="later", commitment=value)["reason"]
        == "revision_retired"
    )
    with db.transaction() as tx:
        assert products.service_version(tx, UUID(product), 1).contract_revision == UUID(
            rev
        )
        assert tx.execute("SELECT count(*) FROM service.product").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM storage.asset").fetchone() == (0,)


def test_registration_and_binding_are_independent_and_target_scoped(client, db):
    _, model = a.setup(client, db)
    x, _ = a.create(client, model)
    y, _ = a.create(client, model, "Y")
    value = composition(x, y)
    call(client, "assets", 403, assetKey="independent", composition=value)
    grant(client, "domain", None, "register_asset")
    grant(client, "dataset", x, "bind_asset")
    call(client, "assets", 404, assetKey="independent", composition=value)
    grant(client, "dataset", y, "bind_asset")
    call(
        client,
        "assets",
        422,
        assetKey="independent",
        composition=value | {"members": value["members"][:1]},
    )
    invalid = composition(x, y)
    invalid["members"][1]["ordinal"] = 0
    call(client, "assets", 422, assetKey="independent", composition=invalid)
    one = call(client, "assets", assetKey="independent", composition=value)["asset"]
    two = call(client, "assets", assetKey="other", composition=value)["asset"]
    permission = grant(client, "asset", one, "manage_asset", "bind_asset")
    args = {"action": "stop", "kind": "asset", "expectedVersion": 1, "basis": "end"}
    call(client, f"targets/{two}/changes", 404, **args)
    g.change(client, permission, {"actions": ["bind_asset"]})
    call(client, f"targets/{one}/changes", 404, **args)
    g.grant(
        client,
        "asset",
        one,
        {"actions": ["manage_asset"]},
        B,
        token="viewer",
        purpose="define",
        status=404,
    )
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM storage.asset WHERE stopped_by IS NULL"
        ).fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM service.product").fetchone() == (0,)


def test_service_competing_changes_and_exit_do_not_touch_other_targets(client, db):
    _, model, x, y, _ = prepare(client, db)
    contract_ref = service(client, model)
    value = terms(contract_ref, x)
    ref = call(client, "products", serviceKey="direct", commitment=value)["product"]
    permission = grant(client, "product", ref, "manage_product")
    path = f"products/{ref}/changes"

    def change(name):
        return client.post(
            "/api/v1/" + path,
            headers={"Authorization": "Bearer viewer"},
            json={
                "domain": "A",
                "purpose": "define",
                "scope": ["batch"],
                "action": "revise",
                "expectedVersion": 1,
                "commitment": value | {"responsible": name},
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(change, ("one", "two")))
    assert sorted(r.status_code for r in replies) == [200, 409]
    assert (
        next(r.json()["reason"] for r in replies if r.status_code == 409)
        == "version_conflict"
    )
    assert call(client, path, 200, action="exit", expectedVersion=2, basis="close")[
        "exited"
    ]
    assert (
        call(client, path, 409, action="revise", expectedVersion=2, commitment=value)[
            "reason"
        ]
        == "target_stopped"
    )
    g.change(client, permission, None)
    call(client, path, 404, action="exit", expectedVersion=2, basis="closed")
    call(client, "products", serviceKey="another", commitment=value)
    call(client, "assets", assetKey="direct", composition=composition(x, y))
    with db.transaction() as tx:
        assert products.service_version(tx, UUID(ref), 1).responsible == "team"
        assert products.service_version(tx, UUID(ref), 2).responsible in ("one", "two")


def test_cross_domain_service_only_binds_signed_equivalent_projection(client, db):
    _, model, _, _, _ = prepare(client, db)

    _, (_, other, base, _) = source(client, B)
    peer = base["modelRevision"]
    grant(client, "dataset", other, "bind_asset", domain=B)
    contract_ref = service(client, model)
    value = terms(contract_ref, other)
    call(client, "products", 404, serviceKey="cross", commitment=value)
    data = m.mapping((model, peer))
    body = data["draft"]["body"]
    for side in ("source", "target"):
        body[side]["grain"] = "entry"
    body.update(purposes=["use"], validFrom=stamp(0), validUntil=stamp(100))
    body["fields"] = [{"source": ["v"], "target": ["code"], "relation": "equivalent"}]

    def bind(name):
        data["shortKey"] = name
        rev = m.register(client, data)["revision"]
        grant(client, "revision", rev, "bind")
        value["bindings"][0]["mapping"] = rev
        return rev

    bind("forward")
    assert (
        call(client, "products", 409, serviceKey="cross", commitment=value)["reason"]
        == "incompatible_input"
    )
    body["direction"] = "both"
    rev = bind("both")
    ref = call(client, "products", serviceKey="cross", commitment=value)["product"]

    l.authorize(client)
    l.stop(client, rev, kind="mapping")
    call(client, "products", 404, serviceKey="blocked", commitment=value)
    with db.transaction() as tx:
        assert products.service_version(tx, UUID(ref), 1).bindings[0].mapping == UUID(
            rev
        )
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
