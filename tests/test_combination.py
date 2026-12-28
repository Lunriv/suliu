"""05.3 同一 U03 双输入请求只变组合依据。算子缺失与授权拒绝分别查证。"""

from copy import deepcopy
from uuid import UUID

import pytest

from suliu.database import Session
from suliu.governance.records import record_restriction

from . import test_corrections as c
from . import test_governance as g
from . import test_identity as identity
from . import test_mapping as m
from . import test_revision_adoption as r
from .test_history import stamp
from .test_registry import A, B
from .test_service import get, known, query

db = g.db
client = g.client
KEY = ["code"]
VALUE = ["meta", "unit"]
WHO = {"token": "viewer", "purpose": "govern"}


@pytest.fixture
def inputs(client):
    return tuple(identity.source(client, d) for d in (A, B))


def relation(
    client, inputs, *, kind="occurrence", proof="contract", name="pair", reverse=False
):
    refs = tuple(info[2]["modelRevision"] for _, info in inputs)
    data = m.mapping(refs)
    data["shortKey"] = name
    body = data["draft"]["body"]
    body.update(
        validFrom=stamp(0),
        validUntil=stamp(100),
        scopeKey="shared",
        purposes=["govern"],
    )
    ends = []
    for side, (end, _) in zip(("source", "target"), inputs, strict=True):
        spec = body[side]
        spec.update(
            domain=end["domain"],
            identity=kind,
            grain="entry",
            matches={"minimum": 1, "maximum": 1, "proof": proof},
        )
        body["fields"][0][side] = KEY
        ends.append(
            {
                "domain": end["domain"],
                "target": {"kind": "source_slice", "ref": end["submission"]},
                "revision": spec["revision"],
                "role": spec["role"],
                "ordinal": 0,
                "keys": [KEY],
                "projection": [VALUE],
            }
        )
    rev = m.register(client, data)["revision"]
    return {
        "mapping": rev,
        "inputs": ends[::-1] if reverse else ends,
        "operation": "equality",
        "targetGrain": "entry",
        "scopeKey": "shared",
    }


def reader(client, inputs, *, links=False):
    for i, (end, _) in enumerate(inputs):
        permissions = {
            "project": [VALUE],
            "read": [VALUE, KEY],
            "describe": [VALUE],
            "disclose": [VALUE],
            "recipient": "viewer",
        }
        if links:
            permissions.update(identity.permission(inputs[1 - i][0]))
        g.grant(client, "submission", end["submission"], permissions, (A, B)[i], **WHO)


def terms(*relations, recipient="viewer"):
    return {
        "actions": ["combine"],
        "combinations": [
            {
                "combination": r,
                "recipient": recipient,
                "validFrom": stamp(10),
                "validUntil": stamp(90),
            }
            for r in relations
        ],
    }


def permit(client, *relations):
    return [
        g.grant(client, "revision", r["revision"], terms(*relations), d, **WHO)["grant"]
        for d, r in zip((A, B), relations[0]["inputs"], strict=True)
    ]


def run(client, relation, status=422, day=50, **kwargs):
    return query(
        client,
        {
            "domain": "A",
            "purpose": "govern",
            "combination": relation,
            "validAt": stamp(day),
        }
        | kwargs,
        status,
        "viewer",
    )


def evidence(db):
    with db.transaction() as tx:
        return tx.execute("""SELECT result,domain_key,details FROM governance.audit WHERE action='combine'
                      ORDER BY happened_at DESC LIMIT 1""").fetchone()


def direct(client, end):
    return query(
        client,
        known(end["submission"], VALUE)
        | {"purpose": "govern", "domain": end["domain"]},
        token="viewer",
    )["result"]


def test_independent_rights_admit_then_revoke_same_request(
    client, db, inputs, monkeypatch
):
    request = relation(client, inputs)
    reader(client, inputs)
    before = [direct(client, end) for end, _ in inputs]
    assert all(before)
    r = run(client, request, 404)
    assert r["reason"] == "not_found" and evidence(db)[:2] == ("denied", "A")
    left, right = request["inputs"]
    first = g.grant(client, "revision", left["revision"], terms(request), A, **WHO)[
        "grant"
    ]
    run(client, request, 404)
    assert evidence(db)[:2] == ("denied", "B")
    second = g.grant(client, "revision", right["revision"], terms(request), B, **WHO)[
        "grant"
    ]
    executed = []
    old = Session.execute

    def record(self, sql, *args, **kwargs):
        executed.append(str(sql).lower())
        return old(self, sql, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "execute", record)
        response = run(client, request)
    assert not any("storage.member" in q for q in executed)
    assert (
        response["reason"] == "operator_unavailable" and "deliveryRef" not in response
    )
    verdict, domain, details = evidence(db)
    assert (verdict, domain) == ("allowed", "A") and details["combination"] == request
    assert details["admission"]["admitted"] and details["admission"][
        "requirements"
    ] == ["join_operator"]
    assert [e["grant"] for e in details["inputs"]] == [first, second]
    assert len({e["read"] for e in details["inputs"]}) == 2
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (2,)
    assert "combine" not in {
        o["operation"] for o in get(client, "capabilities", **WHO)["operations"]
    }
    g.change(client, first, None)
    run(client, request, 404)
    assert evidence(db)[:2] == ("denied", "A")
    assert before == [direct(client, end) for end, _ in inputs]


def test_identity_is_current_and_only_required_when_used(client, db, inputs):
    entity = relation(client, inputs, kind="entity")
    plain = relation(client, inputs, name="plain")
    reader(client, inputs, links=True)
    permit(client, entity, plain)
    pair = {"scopeKey": "shared", "left": inputs[0][0], "right": inputs[1][0]}
    run(client, entity)
    assert evidence(db)[2]["admission"]["identityStatus"] == "unknown"
    pending = identity.decide(client, pair, "propose")["record"]["decision"]
    run(client, entity)
    assert evidence(db)[2]["admission"]["identityStatus"] == "pending"
    accepted = identity.decide(client, pair, previous=pending)["record"]["decision"]
    run(client, entity)
    assert (
        evidence(db)[0] == "allowed"
        and evidence(db)[2]["admission"]["identityDecision"] == accepted
    )
    identity.decide(client, pair, "release", accepted)
    run(client, entity)
    assert (
        evidence(db)[0] == "unresolved"
        and evidence(db)[2]["admission"]["identityStatus"] == "released"
    )
    run(client, plain)
    assert (
        evidence(db)[0] == "allowed"
        and evidence(db)[2]["admission"]["identityDecision"] is None
    )


def test_scopes_semantics_and_narrowing_cannot_substitute_for_each_other(
    client, db, inputs
):
    match = relation(client, inputs)
    reverse = match | {"inputs": match["inputs"][::-1]}
    unknown = relation(client, inputs, proof="declared", name="unknown")
    swapped_key = deepcopy(match)
    swapped_key["inputs"][1]["keys"] = [VALUE]
    reader(client, inputs)
    first, _ = permit(client, match, reverse, unknown, swapped_key)
    run(client, reverse)
    assert evidence(db)[2]["admission"]["mappingStatus"] == "conflict"
    run(client, unknown)
    assert "cardinality_check" in evidence(db)[2]["admission"]["requirements"]
    run(client, swapped_key)
    assert "field_correspondence" in evidence(db)[2]["admission"]["requirements"]
    run(client, match, day=10)
    assert evidence(db)[0] == "allowed"
    run(client, match, 404, day=90)
    wrong = deepcopy(match)
    wrong["inputs"][0]["ordinal"] = 1
    run(client, wrong, 404)
    run(client, match | {"scopeKey": "elsewhere"}, 404)
    run(client, match, 404, purpose="unknown")
    g.change(client, first, terms(wrong), status=422)
    narrowed = terms(match)
    narrowed["combinations"][0]["validFrom"] = stamp(40)
    changed = g.change(client, first, narrowed)["grant"]
    g.change(client, changed, terms(match), status=422)
    run(client, match, 404, day=39)
    run(client, reverse, 404)
    run(client, match)
    assert evidence(db)[0] == "allowed"


def test_hidden_dependencies_and_restriction_are_local(client, db, inputs):
    match = relation(client, inputs)
    reader(client, inputs)
    permit(client, match)
    right = inputs[1][0]
    caps = get(client, "capabilities", domain="B", target=right["submission"], **WHO)
    assert "code" not in caps["descriptor"]["fields"]
    query(
        client,
        known(right["submission"], KEY) | {"domain": "B", "purpose": "govern"},
        403,
        "viewer",
    )
    run(client, match)
    assert evidence(db)[0] == "allowed"
    with db.transaction() as tx:
        record_restriction(
            tx,
            g.ctx("viewer", B, "govern"),
            UUID(right["submission"]),
            path=tuple(KEY),
            action="combine",
            basis="withdrawn",
            position=1,
        )
    result = run(client, match, 403)
    assert "code" not in str(result)
    with db.transaction() as tx:
        assert (
            tx.execute("""SELECT domain_key,details->>'reason' FROM governance.audit
               WHERE result='denied' ORDER BY happened_at DESC LIMIT 1""").fetchone()
            == ("B", "restricted")
        )
    assert direct(client, right)


def test_managed_selection_and_fixed_content_use_real_source_permissions(
    client, db, inputs
):
    match = relation(client, inputs)
    for i, (end, (_, dataset, _, version)) in enumerate(inputs):
        domain = (A, B)[i]
        target = (
            {"kind": "dataset", "ref": dataset, "selections": [version["selection"]]}
            if i == 0
            else {"kind": "content", "ref": version["content"], "dataset": dataset}
        )
        match["inputs"][i]["target"] = target
        g.grant(
            client,
            target["kind"],
            target["ref"],
            {
                "project": [VALUE],
                "read": [VALUE, KEY],
                "describe": [VALUE],
                "disclose": [VALUE],
                "recipient": "viewer",
            },
            domain,
            **WHO,
        )
        g.grant(
            client,
            "submission",
            end["submission"],
            {
                "actions": ["process"],
                "read": [VALUE, KEY],
                "includeIn": [dataset],
                "disclose": [VALUE],
                "recipient": "viewer",
            },
            domain,
            **WHO,
        )
    permit(client, match)
    run(client, match)
    verdict, _, origin = evidence(db)
    assert verdict == "allowed"
    assert [row["contents"] for row in origin["inputs"]] == [
        [info[3]["content"]] for _, info in inputs
    ]
    stale = deepcopy(match)
    stale["inputs"][0]["target"]["selections"] = [inputs[1][1][3]["selection"]]
    assert run(client, stale, 409)["reason"] == "selection_conflict"
    with db.transaction() as tx:
        record_restriction(
            tx,
            g.ctx("viewer", B, "govern"),
            UUID(inputs[1][0]["submission"]),
            path=tuple(KEY),
            action="read",
            basis="withheld",
        )
    run(client, match, 403)


def test_two_roles_of_one_target_keep_independent_evidence(client, db, inputs):
    end, info = inputs[0]
    data = m.mapping((info[2]["modelRevision"],) * 2)
    body = data["draft"]["body"]
    body.update(purposes=["govern"], validFrom=stamp(0), validUntil=stamp(100))
    for side in ("source", "target"):
        body[side].update(
            domain="A",
            grain="entry",
            matches={"minimum": 1, "maximum": 1, "proof": "contract"},
        )
        body["fields"][0][side] = KEY
    ref = m.register(client, data)["revision"]
    actual = {
        "mapping": ref,
        "operation": "equality",
        "scopeKey": "segment",
        "targetGrain": "entry",
        "inputs": [
            {
                "domain": "A",
                "role": role,
                "ordinal": 0,
                "target": {"kind": "source_slice", "ref": end["submission"]},
                "revision": info[2]["modelRevision"],
                "keys": [KEY],
                "projection": [VALUE],
            }
            for role in ("model", "peer")
        ],
    }
    reader(client, inputs)
    g.grant(client, "revision", info[2]["modelRevision"], terms(actual), **WHO)
    run(client, actual)
    verdict, _, details = evidence(db)
    assert verdict == "allowed"
    assert len({item["read"] for item in details["inputs"]}) == 2
    assert len({item["grant"] for item in details["inputs"]}) == 1
    reversed_request = actual | {"inputs": actual["inputs"][::-1]}
    run(client, reversed_request, 404)


def test_actual_member_revision_is_not_the_field_contributor(client, db, inputs):
    (old, (binding, x, base, version)), (right, _) = inputs
    patch = c.send(
        client,
        binding,
        "patch",
        [[{"path": ["meta", "label"], "value": "new"}]],
        [c.identity("k", 2, 1)],
        validFrom=stamp(30),
        validUntil=stamp(60),
    )["submission"]
    r.permit(client, patch, x, "patch")
    adopted = r.adopt(client, x, base, version, patch)
    match = relation(client, inputs, kind="entity")
    content = adopted["content"]
    match["inputs"][0]["target"] = {"kind": "content", "ref": content, "dataset": x}
    left = old | {"submission": patch}
    read = {
        "project": [VALUE],
        "read": [VALUE, KEY],
        "describe": [VALUE],
        "disclose": [VALUE],
        "recipient": "viewer",
        "positions": [0],
    }
    g.grant(client, "content", content, read, **WHO)
    g.grant(
        client,
        "submission",
        old["submission"],
        {
            "actions": ["process"],
            "read": [VALUE, KEY],
            "includeIn": [x],
            "disclose": [VALUE],
            "recipient": "viewer",
        },
        **WHO,
    )
    g.grant(client, "submission", patch, identity.permission(right), **WHO)
    g.grant(
        client,
        "submission",
        right["submission"],
        read | identity.permission(left),
        B,
        **WHO,
    )
    permit(client, match)
    pair = {"left": left, "right": right, "scopeKey": "shared"}
    confirmed = identity.decide(client, pair, start=30, end=60)["record"]["decision"]
    run(client, match)
    verdict, _, details = evidence(db)
    assert (
        verdict == "allowed" and details["admission"]["identityDecision"] == confirmed
    )
    run(client, match, day=60)
    assert evidence(db)[0] == "unresolved"


def test_recipient_and_missing_read_are_independent_of_the_mapping(client, db, inputs):
    match = relation(client, inputs)
    left, right = match["inputs"]
    g.grant(
        client, "revision", left["revision"], terms(match, recipient="other"), A, **WHO
    )
    g.grant(client, "revision", right["revision"], terms(match), B, **WHO)
    run(client, match, 404)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT action FROM governance.audit WHERE result='denied'"
        ).fetchall() == [("project",)]
    reader(client, inputs)
    run(client, match, 404)
    assert evidence(db)[:2] == ("denied", "A")
    assert all(direct(client, end) for end, _ in inputs)
