"""05.2 两个独立域的真实来源事实、身份决定和时态重述。"""

import pytest

from . import test_adoption as a
from . import test_corrections as c
from . import test_governance as g
from . import test_mapping as m
from . import test_revision_adoption as r
from .test_history import stamp
from .test_lineage import authorize
from .test_lineage import post as request
from .test_registry import A, B, contract, draft, post
from .test_service import get
from .test_sources import register

db = g.db
client = g.client


def source(client, domain):
    m.allow(client, "domain", None, domain, "register", "register_source")
    model = m.register(client, draft(c.DESC), domain)["revision"]
    definition = contract(model)
    definition["draft"]["body"]["changes"] = c.POLICY
    binding = register(
        client, m.register(client, definition, domain), domain, trusted=False
    )
    m.allow(client, "source", binding["source"], domain, "submit", purpose="send")
    m.allow(
        client,
        "domain",
        None,
        domain,
        "register_dataset",
        "issue_quality",
        token="user",
        purpose="use",
    )
    m.allow(
        client,
        "revision",
        model,
        domain,
        "bind",
        "compare",
        token="user",
        purpose="use",
    )
    result = post(
        client,
        "datasets",
        {
            "purpose": "use",
            "namespace": "n",
            "stableKey": "x",
            "modelRevision": model,
            "requirements": {},
        },
        domain,
        token="user",
        status=201,
    )
    x = result["dataset"]
    m.allow(
        client,
        "dataset",
        x,
        domain,
        "adopt",
        "manage_dataset",
        token="user",
        purpose="use",
    )
    base = {
        "requirement": result["requirement"],
        "modelRevision": model,
        "expectedSelection": None,
        "basis": "verified",
    }
    ref = post(
        client,
        f"sources/{binding['source']}/submissions",
        {
            "purpose": "send",
            "scope": ["batch"],
            "bindingRevision": 1,
            "submissionKey": None,
            "expectedCount": 2,
            "change": {
                "action": "append",
                "generation": "first",
                "references": [c.identity("k"), c.identity("j")],
                "validFrom": stamp(0),
                "validUntil": stamp(100),
            },
            "members": [c.row("v"), c.row("v")],
        },
        domain,
        status=201,
    )["submission"]
    g.grant(
        client,
        "submission",
        ref,
        {
            "actions": ["process", "assess"],
            "read": c.FIELDS,
            "includeIn": [x],
            "combineIn": [x],
            "copyUntil": "2099-01-01T00:00:00Z",
            "corrections": ["append"],
            "referenceUntil": "2099-01-01T00:00:00Z",
        },
        domain,
    )
    version = post(
        client,
        f"datasets/{x}/adoptions",
        {"purpose": "use", "candidate": base | {"parts": [a.part(ref)]}},
        domain,
        token="user",
        status=201,
    )
    authorize(client, domain)
    return {"domain": domain.key, "submission": ref, "position": 0}, (
        binding,
        x,
        base,
        version,
    )


def permission(peer, actions=("resolve_identity", "verify_identity"), positions=(0,)):
    return {
        "actions": actions,
        "identityScopes": [{"peer": peer["submission"], "scopeKey": "shared"}],
        "positions": positions,
    }


@pytest.fixture
def inputs(client):
    left, details = source(client, A)
    right, _ = source(client, B)
    return {"left": left, "right": right, "scopeKey": "shared"}, details


def allow(client, pair):
    return tuple(
        g.grant(
            client,
            "submission",
            pair[end]["submission"],
            permission(pair[other]),
            domain,
            token="viewer",
            purpose="govern",
        )["grant"]
        for end, other, domain in (("left", "right", A), ("right", "left", B))
    )


def decide(
    client,
    pair,
    action="confirm",
    previous=None,
    relation="same",
    start=0,
    end=100,
    status=201,
    **kwargs,
):
    purpose = kwargs.pop("purpose", "govern")
    return request(
        client,
        "identity-links",
        {
            "purpose": purpose,
            "pair": pair,
            "decision": {
                "action": action,
                "previous": previous,
                "relation": relation if action != "release" else None,
                "basis": "evidence-" + action,
                "validFrom": stamp(start),
                "validUntil": stamp(end),
            }
            | kwargs,
        },
        status=status,
    )


def trace(client, pair, day=50, known=None, status=200):
    return request(
        client,
        "lineage-queries",
        {
            "granularity": "identity",
            "direction": "backward",
            "start": pair,
            "validAt": stamp(day),
            "knownAt": known,
        },
        status=status,
    )


def test_symmetric_link_partial_release_and_history(client, db, inputs):
    pair, _ = inputs
    allow(client, pair)
    caps = get(
        client,
        "capabilities",
        token="viewer",
        purpose="govern",
        operation="resolve_identity",
    )
    assert caps["operations"][0]["bindings"] == [{"operationId": "resolveIdentity"}]
    assert trace(client, pair)["status"] == "unknown"
    pending = decide(client, pair, "propose")
    assert pending["status"] == "pending"
    original = pending["record"]
    reverse = pair | {"left": pair["right"], "right": pair["left"]}
    assert decide(client, reverse, status=409)["reason"] == "identity_conflict"
    accepted = decide(client, reverse, previous=original["decision"])
    assert (
        accepted["status"] == "same"
        and accepted["record"]["previousKnownAt"] == original["knownAt"]
    )
    prior = accepted["record"]["decision"]
    assert trace(client, pair) == accepted
    assert trace(client, pair, known=original["knownAt"]) == pending
    decide(client, pair, "release", original["decision"], status=409)
    decide(client, pair, previous=prior, relation="different", status=409)
    split = decide(client, pair, "release", prior, start=30, end=60)
    assert split["status"] == "released" and split["record"]["previous"] == prior
    assert trace(client, pair, known=split["record"]["previousKnownAt"]) == accepted
    assert [trace(client, pair, n)["status"] for n in (0, 29, 30, 59, 60, 99, 100)] == [
        "same",
        "same",
        "released",
        "released",
        "same",
        "same",
        "unknown",
    ]
    decide(client, pair, "release", prior, start=20, end=70, status=409)
    changed = decide(
        client,
        pair,
        previous=split["record"]["decision"],
        relation="different",
        start=30,
        end=60,
    )
    assert changed["status"] == "different"
    assert trace(client, pair, known=split["record"]["knownAt"]) == split
    assert trace(client, reverse) == changed
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM governance.identity_link"
        ).fetchone() == (4,)
        assert tx.execute(
            "SELECT count(*) FROM ingestion.revision_occurrence"
        ).fetchone() == (4,)
        assert tx.execute("SELECT count(*) FROM storage.member").fetchone() == (4,)


def test_both_authorities_position_scope_and_current_revocation(client, db, inputs):
    pair, _ = inputs
    left, right = pair["left"], pair["right"]
    l = g.grant(
        client,
        "submission",
        left["submission"],
        permission(right),
        A,
        token="viewer",
        purpose="govern",
    )["grant"]
    decide(client, pair, status=404)
    trace(client, pair, status=404)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM governance.identity_link"
        ).fetchone() == (0,)
        assert tx.execute(
            "SELECT DISTINCT domain_key FROM governance.audit WHERE result='denied'"
        ).fetchall() == [("B",)]
    g.grant(
        client,
        "submission",
        right["submission"],
        permission(left),
        B,
        token="viewer",
        purpose="govern",
    )
    decide(client, pair | {"right": right | {"position": 1}}, status=404)
    decide(client, pair | {"scopeKey": "elsewhere"}, status=404)
    decide(client, pair, purpose="elsewhere", status=404)
    g.change(client, l, permission(right, positions=(0, 1)), status=422)
    accepted = decide(client, pair)
    old = accepted["record"]["knownAt"]
    reduced = g.change(client, l, permission(right, actions=["verify_identity"]))[
        "grant"
    ]
    decide(client, pair, "release", accepted["record"]["decision"], status=404)
    assert trace(client, pair, known=old) == accepted
    g.change(client, reduced, None)
    trace(client, pair, known=old, status=404)


def test_source_correction_never_retargets_a_link(client, inputs):
    pair, (binding, x, base, version) = inputs
    allow(client, pair)
    decide(client, pair, end=101, status=409)
    accepted = decide(client, pair)
    ref = c.send(
        client,
        binding,
        "patch",
        [[{"path": ["code"], "value": "new"}]],
        [c.identity("k", 2, 1)],
        validFrom=stamp(30),
        validUntil=stamp(60),
    )["submission"]
    r.permit(client, ref, x, "patch")
    r.adopt(client, x, base, version, ref)
    assert trace(client, pair, known=accepted["record"]["knownAt"]) == accepted
    current = trace(client, pair)
    assert (
        current["status"] == "pending" and current["reason"] == "source_not_established"
    )
    assert current["record"] == accepted["record"]
    assert trace(client, pair, 29) == trace(client, pair, 60) == accepted
    revised = pair | {"left": pair["left"] | {"submission": ref}}
    g.grant(
        client,
        "submission",
        ref,
        permission(pair["right"]),
        token="viewer",
        purpose="govern",
    )
    trace(client, revised, status=404)
    for end, other, domain in (("left", "right", A), ("right", "left", B)):
        m.allow(client, "domain", None, domain, "trace", purpose="govern")
        g.grant(
            client,
            "submission",
            revised[end]["submission"],
            permission(revised[other]),
            domain,
            token="owner",
            purpose="govern",
        )
    result = request(
        client,
        "lineage-queries",
        {
            "granularity": "identity",
            "direction": "backward",
            "start": revised,
            "validAt": stamp(50),
        },
        token="owner",
    )
    assert result["status"] == "unknown"
    assert (
        decide(
            client, pair, "release", accepted["record"]["decision"], start=30, end=60
        )["status"]
        == "released"
    )


def test_dispute_and_weak_candidates_cannot_establish_identity(client, inputs):
    pair, (binding, *_) = inputs
    allow(client, pair)
    decide(client, pair, action="release", status=409)
    decide(client, pair, action="confirm", relation=None, status=422)
    decide(client, pair, action="confirm", start=10, end=10, status=422)
    decide(client, pair, action="confirm", basis="", status=422)
    pending = decide(client, pair, "propose")
    c.send(
        client,
        binding,
        "append",
        [c.row("conflict")],
        [c.identity("k")],
        validFrom=stamp(0),
        validUntil=stamp(100),
    )
    original = pending["record"]
    assert trace(client, pair, known=original["knownAt"]) == pending
    assert trace(client, pair)["reason"] == "source_not_established"
    assert (
        decide(client, pair, previous=original["decision"], status=409)["reason"]
        == "source_not_established"
    )
    assert decide(client, pair, "release", original["decision"])["status"] == "released"


def test_semantic_mapping_cannot_bind_members_and_survives_release(client, db, inputs):
    pair, (_, _, base, _) = inputs
    allow(client, pair)
    with db.transaction() as tx:
        target = tx.execute(
            """SELECT b.target_revision FROM ingestion.submission s
                JOIN ingestion.binding i ON (s.source_id,s.binding_revision)=(i.source_id,i.revision)
                JOIN model.binding b ON b.revision_id=i.contract_revision WHERE s.id=%s""",
            (pair["right"]["submission"],),
        ).fetchone()[0]
    models = (base["modelRevision"], str(target))
    data = m.mapping(models)
    body = data["draft"]["body"]
    for end in ("source", "target"):
        body[end].update(identity="entity", grain="entry")
        body["fields"][0][end] = ["code"]
    body.update(
        validFrom=stamp(0),
        validUntil=stamp(100),
        scopeKey="shared",
        purposes=["govern"],
    )
    rev = m.register(client, data)["revision"]
    for domain, ref in ((A, rev), (A, models[0]), (B, models[1])):
        m.allow(
            client, "revision", ref, domain, "compare", token="viewer", purpose="govern"
        )

    def compare():
        return m.compare(
            client,
            models,
            [rev],
            token="viewer",
            purpose="govern",
            path="code",
            targetGrain="entry",
            scopeKey="shared",
            validAt=stamp(50),
        )

    interpretation = compare()
    assert (
        interpretation["status"] == "resolved"
        and "identity_link" in interpretation["requirements"]
    )
    assert trace(client, pair)["status"] == "unknown"
    accepted = decide(client, pair)
    decide(client, pair, "release", accepted["record"]["decision"])
    assert compare() == interpretation and trace(client, pair)["status"] == "released"


def test_receipt_rollback_and_audit_are_scoped_to_both_ends(client, db, inputs):
    pair, _ = inputs
    allow(client, pair)
    assert (
        decide(client, pair, basis="x" * db.settings.max_response_bytes, status=422)[
            "reason"
        ]
        == "response_limit"
    )
    assert trace(client, pair)["status"] == "unknown"
    decide(client, pair)
    with db.transaction() as tx:
        records = tx.execute("""SELECT a.domain_key,a.details->'positions',a.details->'identityScope'->>'peer'
                 FROM governance.identity_link l JOIN governance.audit a ON a.id IN(l.first_audit,l.second_audit)
                 ORDER BY a.domain_key""").fetchall()
        assert records == [
            ("A", [0], pair["right"]["submission"]),
            ("B", [0], pair["left"]["submission"]),
        ]
        assert tx.execute(
            "SELECT count(*) FROM governance.audit WHERE action='resolve_identity'"
        ).fetchone() == (2,)
