"""05.1 确定修订的跨域解释。单独取得描述和比较资格，不授予任何组合权。"""

from copy import deepcopy

import pytest

from suliu.database import Session

from . import test_governance as g
from .test_registry import FLAT, A, B, contract, draft, issue, post
from .test_retirement import decide, permit
from .test_service import get

db = g.db
client = g.client
START = "2026-01-01T00:00:00Z"
END = "2026-02-01T00:00:00Z"


def allow(client, kind, ref, domain, *actions, token="owner", purpose="register"):
    return g.grant(
        client,
        kind,
        ref,
        {"actions": list(actions)},
        domain,
        token=token,
        purpose=purpose,
    )


def register(client, body, domain=A, *, previous=None, sign=True, status=201):
    path = (
        f"definitions/{previous['definition']}/revisions" if previous else "definitions"
    )
    ref = post(client, path, body, domain, status=status)
    if status != 201:
        return ref
    allow(
        client,
        "revision",
        ref["revision"],
        domain,
        "issue",
        "bind",
        "compare",
        "describe_revision",
    )
    if sign:
        issue(client, ref, domain, previous=body["expectedRevision"])
    return ref


@pytest.fixture
def pair(client):
    for domain in (A, B):
        allow(client, "domain", None, domain, "register")
    return tuple(register(client, draft(FLAT), domain)["revision"] for domain in (A, B))


def mapping(pair, previous=None, *, peer=B):
    def end(domain, revision, role):
        return {
            "domain": domain.key,
            "revision": revision,
            "role": role,
            "grain": "row",
            "identity": "occurrence",
            "matches": {"minimum": 0, "maximum": 1},
            "unmatched": "keep",
        }

    data = draft({}, previous)
    data["draft"]["body"] = {
        "kind": "mapping",
        "source": end(A, pair[0], "model"),
        "target": end(peer, pair[1], "peer"),
        "direction": "forward",
        "fields": [{"source": ["id"], "target": ["id"], "relation": "equivalent"}],
        "purposes": ["register"],
        "scopeKey": "segment",
        "validFrom": START,
        "validUntil": END,
    }
    return data


def compare(
    client,
    pair,
    refs,
    *,
    path="id",
    action="equality",
    reverse=False,
    token="owner",
    purpose="register",
    status=200,
    **options,
):
    left, right = pair[::-1] if reverse else pair
    request = {
        "revisions": refs,
        "writerDomain": "A",
        "readerDomain": "B",
        "writerRole": "model",
        "readerRole": "peer",
        "targetGrain": "row",
        "scopeKey": "segment",
        "validAt": START,
    }
    if reverse:
        request.update(
            writerDomain="B", readerDomain="A", writerRole="peer", readerRole="model"
        )
    return post(
        client,
        f"revisions/{left}/comparisons",
        {
            "readerRevision": right,
            "purpose": purpose,
            "operations": [
                {"action": action, "path": [path] if isinstance(path, str) else path}
            ],
            "mapping": request | options,
        },
        token=token,
        status=status,
    )


def test_explicit_selection_issued_bindings_and_scope(client, db, pair, monkeypatch):
    assert compare(client, pair, [])["reasons"] == ["mapping_required"]
    first = register(client, mapping(pair), sign=False)
    ref = first["revision"]
    compare(client, pair, [ref], status=409)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM model.binding WHERE revision_id=%s", (ref,)
        ).fetchone() == (0,)
    issue(client, first)
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT role,ordinal,target_revision::text,direction FROM model.binding
        WHERE revision_id=%s ORDER BY ordinal""",
            (ref,),
        ).fetchall() == [
            ("model", 0, pair[0], "forward"),
            ("peer", 1, pair[1], "forward"),
        ]
        assert set(
            tx.execute(
                "SELECT issuance FROM model.revision WHERE id=%s", (ref,)
            ).fetchone()[0]["endpoints"]
        ) == {"model", "peer"}
    allow(client, "definition", first["definition"], A, "revise")
    second = mapping(pair, ref)
    second["draft"]["body"]["direction"] = "both"
    other = register(client, second, previous=first)["revision"]
    queries = []
    execute = Session.execute

    def record(self, query, *args, **kwargs):
        queries.append(str(query).lower())
        return execute(self, query, *args, **kwargs)

    monkeypatch.setattr(Session, "execute", record)
    assert compare(client, pair, [other, ref])["status"] == "ambiguous"
    result = compare(client, pair, [ref, ref])
    assert result["status"] == "resolved" and result["revision"] == ref
    assert result["requirements"] == ["cardinality_check"]
    assert compare(client, pair, [ref], reverse=True)["reasons"] == ["direction"]
    reverse = compare(client, pair, [other, ref], reverse=True)
    assert (reverse["direction"], reverse["writer"]["revision"]) == ("reverse", pair[1])
    for key, value, why in (
        ("readerRole", "third", "endpoint"),
        ("scopeKey", None, "scope"),
        ("targetGrain", "batch", "grain"),
        ("validAt", END, "validity"),
        ("validAt", "2025-12-31T23:59:59Z", "validity"),
    ):
        assert compare(client, pair, [ref], **{key: value})["reasons"] == [why]
    assert compare(client, pair, [ref], path="n")["reasons"] == ["unmapped_field"]
    assert not any("storage." in q or "ingestion." in q for q in queries)


def test_each_domain_and_purpose_are_checked(client, db, pair):
    ref = register(client, mapping(pair))["revision"]
    for rev in (ref, pair[0]):
        allow(client, "revision", rev, A, "compare", "describe_revision", token="user")
    compare(client, pair, [ref], token="user", status=404)
    get(client, f"revisions/{ref}", purpose="register", status=404)
    with db.transaction() as tx:
        assert set(
            tx.execute(
                """SELECT domain_key,action FROM governance.audit WHERE result='denied'"""
            ).fetchall()
        ) == {("B", "compare"), ("B", "describe_revision")}
    allow(client, "revision", pair[1], B, "compare", "describe_revision", token="user")
    assert compare(client, pair, [ref], token="user")["status"] == "resolved"
    assert (
        get(client, f"revisions/{ref}", purpose="register")["definition"]["body"][
            "kind"
        ]
        == "mapping"
    )
    for domain, rev in ((A, ref), (A, pair[0]), (B, pair[1])):
        allow(client, "revision", rev, domain, "compare", token="user", purpose="use")
    assert compare(client, pair, [ref], token="user", purpose="use")["reasons"] == [
        "purpose"
    ]


def test_contract_is_not_interchangeable_with_underlying_model(client, pair):
    target = register(client, contract(pair[1]), B)["revision"]
    actual = (pair[0], target)
    ref = register(client, mapping(actual))["revision"]
    assert compare(client, pair, [ref])["reasons"] == ["endpoint"]
    assert compare(client, actual, [ref])["status"] == "resolved"


def test_comparison_checks_shared_model_once_per_request(client, db, pair):
    # 两个契约共享一个模型。角色与契约各自保留，底层比较权只核一次。
    left = register(client, contract(pair[0]))["revision"]
    right = register(client, contract(pair[0]) | {"shortKey": "other"})["revision"]
    endpoints = (left, right)
    ref = register(client, mapping(endpoints, peer=A))["revision"]
    for rev in (left, right, ref):
        allow(client, "revision", rev, A, "compare", token="viewer")
    compare(client, endpoints, [ref], readerDomain="A", token="viewer", status=404)
    for _ in range(2):
        result = compare(client, endpoints, [ref], readerDomain="A")
        assert result["status"] == "resolved"
    with db.transaction() as tx:
        rows = tx.execute(
            """SELECT target->>'ref', count(*), count(DISTINCT request_ref)
               FROM governance.audit WHERE action='compare' AND result='allowed'
               GROUP BY target->>'ref'"""
        ).fetchall()
    assert sorted(rows) == sorted((rev, 2, 2) for rev in (left, right, pair[0], ref))


def test_invalid_mapping_never_binds(client, pair):
    for patch in (
        {"validUntil": START},
        {"fields": [{"source": ["id"], "target": ["bad"], "relation": "equivalent"}]},
        {
            "direction": "both",
            "fields": [
                {"source": ["id"], "target": ["id"], "relation": "contained_by"}
            ],
        },
    ):
        data = mapping(pair)
        data["draft"]["body"].update(patch)
        register(client, data, status=422)
    for patch in (
        {"grain": "wrong"},
        {"role": "model"},
        {"matches": {"minimum": 2, "maximum": 1}},
    ):
        data = mapping(pair)
        data["draft"]["body"]["target"].update(patch)
        register(client, data, status=422)
    unsigned = register(client, draft(FLAT) | {"shortKey": "other"}, B, sign=False)[
        "revision"
    ]
    register(client, mapping((pair[0], unsigned)), status=409)


def test_directed_conversion_and_contribution_requirements(client, pair):
    left = deepcopy(FLAT)
    left["fields"]["n"]["value"]["additive"] = True
    right = deepcopy(left)
    right["grain"] = "group"
    right["fields"]["amount"] = right["fields"].pop("n")
    right["fields"]["amount"]["value"].update(unit="v", scale=1)
    endpoints = tuple(
        register(client, draft(desc) | {"shortKey": "scaled"}, domain)["revision"]
        for domain, desc in ((A, left), (B, right))
    )
    data = mapping(endpoints)
    body = data["draft"]["body"]
    body["source"].update(
        identity="source_object",
        matches={"minimum": 1, "maximum": None, "proof": "contract"},
    )
    body["target"].update(grain="group", identity="entity")
    field = {"source": ["n"], "target": ["amount"], "relation": "equivalent"}
    body["fields"] = [field]
    plain = register(client, data)["revision"]
    result = compare(
        client, endpoints, [plain], path="n", action="add", targetGrain="group"
    )
    assert result["status"] == "conflict"
    assert set(result["fields"][0]["conflicts"]) == {"unit", "decimal_precision"}
    data["shortKey"] = "converted"
    field.update(
        relation="conversion", conversion={"rule": "u-to-v", "rounding": "half_even"}
    )
    body["direction"] = "both"
    register(client, data, status=422)
    field["conversion"]["inverseRule"] = "v-to-u"
    ref = register(client, data)["revision"]
    result = compare(
        client, endpoints, [ref], path="n", action="add", targetGrain="group"
    )
    assert result["status"] == "resolved"
    assert set(result["requirements"]) == {
        "cardinality_check",
        "identity_link",
        "source_identity",
        "grain_alignment",
        "conversion_check",
        "contribution_rule",
    }
    mapped = result["fields"][0]
    assert (
        mapped["writerMeasure"]["unit"] == "u" and mapped["readerMeasure"]["scale"] == 1
    )
    assert mapped["target"] == ["amount"] and mapped["conversionRule"] == "u-to-v"
    rev = compare(client, endpoints, [ref], path="amount", reverse=True)
    assert rev["fields"][0]["conversionRule"] == "v-to-u"
    assert rev["reader"]["matches"]["maximum"] is None


def test_meaning_null_time_and_reference_are_operation_specific(client, pair):
    left = deepcopy(FLAT)
    right = deepcopy(FLAT)
    for name, desc in (("a", left), ("b", right)):
        desc["fields"]["id"]["meaning"] = name
        desc["fields"]["n"].update(required=False, nullable=True)
    endpoints = tuple(
        register(client, draft(desc) | {"shortKey": "semantics"}, domain)["revision"]
        for domain, desc in ((A, left), (B, right))
    )
    data = mapping(endpoints)
    body = data["draft"]["body"]
    body["fields"] += [
        {"source": ["n"], "target": ["n"], "relation": "equivalent"},
        {
            "source": ["t"],
            "target": ["t"],
            "relation": "conversion",
            "conversion": {"rule": "time", "rounding": "exact"},
        },
    ]
    ref = register(client, data)["revision"]
    assert compare(client, endpoints, [ref])["fields"][0]["conflicts"] == ["meaning"]
    assert compare(client, endpoints, [ref], path="t")["fields"][0]["missing"] == [
        "time_basis"
    ]
    assert (
        compare(client, endpoints, [ref], path="n", action="read")["status"]
        == "resolved"
    )
    result = compare(client, endpoints, [ref], path="n")
    assert result["status"] == "unknown" and set(result["fields"][0]["missing"]) == {
        "missing_policy",
        "null_policy",
    }
    data["shortKey"] = "references"
    body["fields"][0]["relation"] = "reference"
    body["fields"][2]["conversion"]["timeBasis"] = "UTC"
    for side in ("source", "target"):
        body[side].update(
            missing="reject",
            nulls="unmatched",
            matches={"minimum": 1, "maximum": 1, "proof": "contract"},
        )
    ref = register(client, data)["revision"]
    for path in ("id", "n", "t"):
        assert compare(client, endpoints, [ref], path=path)["status"] == "resolved"
    assert compare(client, endpoints, [ref], action="read")["fields"][0][
        "conflicts"
    ] == ["reference_only"]


def test_binding_authority_rechecked_on_issue(client, db, pair):
    allow(client, "domain", None, A, "register", token="user")
    for domain, rev in zip((A, B), pair):
        grant = allow(client, "revision", rev, domain, "bind", token="user")
    ref = post(client, "definitions", mapping(pair), token="user", status=201)
    allow(client, "revision", ref["revision"], A, "issue", token="user")
    post(
        client,
        f"grants/{grant['grant']}/changes",
        {"purpose": "manage", "expectedRevision": grant["grant"], "permissions": None},
        B,
        token="admin",
    )
    issue(client, ref, token="user", status=404)
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT issued_at,issuance,b.target_revision FROM model.revision r
                  LEFT JOIN model.binding b ON b.revision_id=r.id WHERE r.id=%s""",
            (ref["revision"],),
        ).fetchall() == [(None, None, None)]


def test_same_revision_different_roles_and_stopped_binding(client, db, pair):
    endpoints = (pair[0], pair[0])
    data = mapping(endpoints)
    data["draft"]["body"]["target"].update(domain="A", identity="entity")
    first = register(client, data)["revision"]
    resolved = compare(client, endpoints, [first], readerDomain="A")
    assert resolved["writer"]["identity"] == "occurrence"
    assert resolved["reader"]["identity"] == "entity"
    assert "identity_link" in resolved["requirements"]
    with db.transaction() as tx:
        evidence = tx.execute(
            "SELECT issuance FROM model.revision WHERE id=%s", (first,)
        ).fetchone()[0]["endpoints"]
        assert evidence["model"] == evidence["peer"]
    pending = register(client, data | {"shortKey": "later"}, sign=False)
    permit(client, pair[0])
    allow(client, "domain", None, A, "trace", token="viewer", purpose="govern")
    decide(client, pair[0], appliesTo="binding")
    assert issue(client, pending, status=409)["reason"] == "adoption_stopped"
    assert compare(client, endpoints, [first], readerDomain="A")["status"] == "resolved"


def test_nested_paths_keep_parent_and_collection_semantics(client, pair):
    item = {"type": "object", "fields": {"inner": FLAT["fields"]["id"]}}
    desc = {
        "grain": "row",
        "ordered": False,
        "fields": {
            "optional": {"required": False, "value": item},
            "many": {"value": {"type": "array", "items": item}},
        },
    }
    endpoints = (
        register(client, draft(desc) | {"shortKey": "nested"})["revision"],
        pair[1],
    )
    for parent, kind, reason in (
        ("optional", "conflicts", "required"),
        ("many", "missing", "collection_grain"),
    ):
        data = mapping(endpoints)
        path = [parent, "inner"]
        data["draft"]["body"]["fields"][0]["source"] = path
        ref = register(client, data | {"shortKey": parent})["revision"]
        mapped = compare(client, endpoints, [ref], path=path, action="read")
        assert mapped["fields"][0][kind] == [reason]
