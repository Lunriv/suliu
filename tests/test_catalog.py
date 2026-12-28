"""公开发现与已有查询使用同一权限和切面，不读取成员正文。"""

from uuid import UUID

from suliu.governance.records import record_restriction

from . import test_governance as g
from . import test_mapping as mappings
from .test_joint import A_ROWS, permit
from .test_registry import FLAT
from .test_service import get, known, permissions, query

db, client = g.db, g.client
SEARCH = "catalog/search"
FIELDS = "catalog/fields"


def test_only_visible_metadata_participates_in_search(client, db):
    ref = g.load_batch(client)
    grant = g.grant(client, "submission", str(ref), permissions())
    assert get(client, SEARCH, q="internal")["items"] == []
    assert get(client, SEARCH, q="secret")["items"] == []
    assert get(client, SEARCH, path=["array", "y"])["items"] == []
    page = get(client, SEARCH, q="NAME")
    (hit,) = page["items"]
    assert hit["target"] == {"kind": "source_slice", "ref": str(ref)}
    assert hit["matches"][0]["path"] == ["name"]
    assert "internal" not in str(page)
    assert get(client, SEARCH, q="name", token="viewer")["items"] == []
    assert get(client, SEARCH, q="name", purpose="not-granted")["items"] == []
    fields = get(client, FIELDS, target=ref, path=["array", "x"])
    (field,) = fields["items"]
    assert field["path"] == ["array", "x"]
    assert [s["type"] for s in field["containers"]] == ["array", "object"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone()[0] == 0
        record_restriction(
            tx,
            g.ctx(),
            UUID(str(ref)),
            basis="hidden",
            path=("name",),
            action="describe",
        )
    assert not get(client, SEARCH, q="name")["items"]
    g.change(
        client,
        grant["grant"],
        {"actions": ["verify_delivery"], "describe": [["array", "x"]]},
    )
    assert get(client, SEARCH)["items"] == []
    assert get(client, FIELDS, target=ref)["items"][0]["path"] == ["array", "x"]
    get(client, FIELDS, target=ref, token="viewer", status=404)


def test_semantics_units_and_paging_are_bound_to_the_visible_set(client, db):
    source = g.setup_source(client, descriptor=FLAT)
    refs = [g.submit(client, source, A_ROWS, count=2)["submission"] for _ in range(5)]
    for ref in refs:
        g.grant(client, "submission", ref, permit([["n"], ["id"]]))
    params = {
        "kind": "source_slice",
        "q": "old",
        "dimension": "d",
        "unit": "u",
        "fieldType": "decimal",
    }
    assert get(client, SEARCH, **(params | {"unit": "U"}))["items"] == []
    page = get(client, SEARCH, limit=2, **params)
    assert len(page["items"]) == 2
    cursor = page["nextCursor"]
    for changed in ({"purpose": "other"}, {"q": "n"}, {"token": "viewer"}):
        get(client, SEARCH, limit=2, cursor=cursor, status=409, **(params | changed))
    seen = []
    while True:
        seen.extend(item["target"]["ref"] for item in page["items"])
        if not page["nextCursor"]:
            break
        page = get(client, SEARCH, limit=2, cursor=page["nextCursor"], **params)
    assert len(seen) == len(set(seen)) == 5 and set(seen) == set(refs)
    hit = page["items"][0]
    options = {k: v for k, v in hit["description"].items() if k != "operationId"}
    info = get(client, "capabilities", **options)
    field = get(client, FIELDS, **options, fieldType="decimal")["items"][0]
    assert field["field"] == info["descriptor"]["fields"]["n"]
    assert get(client, FIELDS, **options, limit=1)["nextCursor"]
    with db.transaction() as tx:
        record_restriction(tx, g.ctx(), UUID(refs[-1]), basis="revoke", action="list")
    get(client, SEARCH, limit=2, cursor=cursor, status=409, **params)
    assert query(client, known(refs[-1], ("id",)))["result"]


def test_list_only_is_not_a_field_grant(client):
    ref = g.load_batch(client)
    g.grant(client, "submission", str(ref), {"actions": ["list"]})
    assert get(client, SEARCH)["items"][0]["target"]["ref"] == str(ref)
    assert not get(client, SEARCH, q="name")["items"]
    get(client, FIELDS, target=ref, status=403)
    query(client, known(ref, ("name",)), 403)


def test_mapping_requires_both_visible_endpoints(client):
    sources = [g.setup_source(client, domain, FLAT) for domain in (g.A, g.B)]
    pair = []
    for domain, source in zip((g.A, g.B), sources, strict=True):
        submission = g.submit(client, source, A_ROWS, domain, count=2)["submission"]
        g.grant(client, "submission", submission, permit([["id"]]), domain)
        pair.append(get(client, "catalog", domain=domain.key)["items"][0]["revision"])
    data = mappings.mapping(pair)
    data["draft"]["body"].update(validUntil=None, purposes=["use"], scopeKey=None)
    mapping = mappings.register(client, data)["revision"]
    for rev in (pair[0], mapping):
        g.grant(client, "revision", rev, {"actions": ["describe_revision"]})
    assert not get(client, SEARCH, mapping=mapping)["items"]
    g.grant(client, "revision", pair[1], {"actions": ["describe_revision"]}, g.B)
    (hit,) = get(client, SEARCH, mapping=mapping)["items"]
    fields = get(client, FIELDS, target=hit["target"]["ref"], mapping=mapping)
    (relation,) = fields["items"][0]["relations"]
    assert relation["revision"] == mapping
    assert relation["direction"] == "forward" and relation["side"] == "source"
    assert relation["relation"] == "equivalent"


def test_nullable_container_and_repeated_names_remain_separate(client):
    value = {"value": {"type": "text"}}
    descriptor = {
        "ordered": False,
        "grain": "object",
        "fields": {
            "x.y": value,
            "x": {
                "nullable": True,
                "required": False,
                "label": "group",
                "meaning": "collection",
                "value": {
                    "type": "array",
                    "itemNullable": True,
                    "items": {"type": "object", "fields": {"y": value, "z": value}},
                },
            },
        },
    }
    source = g.setup_source(client, descriptor=descriptor)
    ref = g.submit(client, source, [{"x.y": "q", "x": None}], count=1)["submission"]
    g.grant(client, "submission", ref, permit([["x.y"], ["x", "y"]]))
    item = get(client, FIELDS, target=ref, fieldType="array", q="group")["items"][0]
    assert item["path"] == ["x", "y"]
    first, second = item["containers"]
    assert first["nullable"] and not first["required"] and first["itemNullable"]
    assert first["meaning"] == "collection" and not second["meaning"]
    assert not item["field"]["meaning"]
    assert not get(client, SEARCH, meaning="collection")["items"]
    assert get(client, FIELDS, target=ref, path=["x.y"])["items"][0]["path"] == ["x.y"]
    assert not get(client, FIELDS, target=ref, path=["x", "z"])["items"]


def test_declaration_search_batches_and_never_reads_content(client, db, monkeypatch):
    from suliu.database import Session

    from .test_joint import permit

    source = g.setup_source(client, descriptor=FLAT)
    statements = []
    execute = Session.execute

    def observed(tx, sql, *args, **kwargs):
        statements.append(str(sql))
        return execute(tx, sql, *args, **kwargs)

    monkeypatch.setattr(Session, "execute", observed)
    costs = []
    for _ in range(5):
        ref = g.submit(client, source, A_ROWS, count=2)["submission"]
        g.grant(client, "submission", ref, permit([["id"], ["n"]]))
        statements.clear()
        assert get(client, SEARCH, q="old", limit=1)["items"]
        assert all(
            "storage.member" not in q and "storage.payload" not in q for q in statements
        )
        costs.append(len(statements))
    assert len(set(costs)) == 1
