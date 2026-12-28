"""06.2 从单数据集首发到受控切回。不以交付或当前采用推断供应。"""

from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import pytest

from suliu import publication, storage
from suliu.service import releases

from . import test_adoption as a
from . import test_evolution as e
from . import test_governance as g
from . import test_judgments as j
from . import test_quality as q
from . import test_quality_trace as quality_trace
from . import test_service_targets as t
from .test_registry import post
from .test_service import get

db = g.db
client = g.client
ACTIONS = ["prepare_release", "select_release", "verify_release"]
WINDOW = {"key": "main", "recipient": "consumer"}


def permit(api, ref, kind="dataset", actions=ACTIONS, purpose="use"):
    return g.grant(
        api,
        kind,
        ref,
        {"actions": actions, "releaseRecipients": ["consumer"]},
        purpose=purpose,
        token="viewer",
    )["grant"]


def setup(api, db, rules=None, actions=ACTIONS):
    binding, model = a.setup(api, db)
    x, base = a.create(api, model, rules=rules)
    permit(api, x, actions=actions)
    return binding, x, base


def adopt(api, binding, x, base, values="ab", prev=None, **terms):
    s = a.submit_values(api, binding, values)
    a.permit(api, s, x, **terms)
    proof = g.grant(api, "submission", s, a.PERMIT | {"includeIn": [x]}, token="viewer")
    result = a.adopt(api, x, base | {"expectedSelection": prev}, a.part(s))
    return result | {"source": s, "grant": proof["grant"]}


def prepare(
    api,
    x,
    content,
    prev=None,
    *,
    supply=WINDOW,
    status=201,
    target=None,
    items=None,
    purpose="use",
    domain=g.A,
    **pin,
):
    return post(
        api,
        "releases",
        {
            "purpose": purpose,
            "candidate": {
                "target": target or {"kind": "dataset", "ref": x},
                "expectedSelection": prev,
                "supply": supply,
                "items": items or [{"content": content, **pin}],
            },
        },
        domain,
        token="viewer",
        status=status,
    )


def choose(
    api, ref, prev=None, approval="one", status=201, quality=None, *, domain=g.A
):
    return post(
        api,
        f"releases/{ref}/selections",
        {
            "purpose": "use",
            "approval": approval,
            "expectedSelection": prev,
            "quality": quality or {},
        },
        domain,
        token="viewer",
        status=status,
    )


def verify(api, ref, prev=None, approval="one", status=200, **options):
    return get(
        api,
        f"releases/{ref}/selections",
        token="viewer",
        status=status,
        expectedSelection=prev or "first",
        approval=approval,
        scopeKey="main",
        recipient="consumer",
        **options,
    )


def current(db, x):
    with db.transaction() as tx:
        return releases.head(
            tx, releases.DatasetRef(kind="dataset", ref=x), "use", "consumer"
        )


def test_first_switch_back_and_exact_recovery(client, db):
    binding, x, base = setup(client, db)
    one = adopt(client, binding, x, base)
    assert {
        i["operation"]: i["bindings"][0]["operationId"]
        for i in get(client, "capabilities", token="viewer")["operations"]
    } == {
        "prepare_release": "prepareRelease",
        "select_release": "selectRelease",
        "verify_release": "verifyRelease",
    }
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    assert "correction" in schemas["Candidate"]["properties"]
    assert "expectedSelection" in schemas["ReleaseCandidate"]["required"]
    assert "manifest" in schemas["ReleaseSelection"]["properties"]
    candidate = prepare(client, x, one["content"])
    doc = candidate["manifest"]
    r1 = doc["release"]
    assert candidate["missing"] == {} and current(db, x)[0] is None
    verify(client, r1, status=404)
    first = choose(client, r1)
    s1 = first["selection"]
    assert first["manifest"] == doc and first["number"] == 1
    two = adopt(client, binding, x, base, "cd", one["selection"])
    with db.transaction() as tx:
        assert storage.heads(tx, UUID(x))[""].content == UUID(two["content"])
        assert tx.execute(
            "SELECT (SELECT count(*) FROM storage.asset),(SELECT count(*) FROM service.product),(SELECT count(*) FROM service.handoff)"
        ).fetchone() == (0, 0, 0)
    assert current(db, x)[:3] == (UUID(s1), 1, UUID(r1))
    assert verify(client, r1) == first
    prepare(client, x, two["content"], supply=WINDOW | {"key": "different"}, status=409)
    r2 = prepare(client, x, two["content"], s1)["manifest"]["release"]
    second = choose(client, r2, s1, "two")
    s2 = second["selection"]
    third = choose(client, r1, s2, "three")
    s3 = third["selection"]
    assert s1 != s3 and third["number"] == 3 and third["manifest"] == doc
    assert choose(client, r2, s1, "two", 409)["reason"] == "selection_conflict"
    assert current(db, x)[:3] == (UUID(s3), 3, UUID(r1))
    assert verify(client, r2, s1, "two") == second | {
        "effectiveUntil": third["effectiveAt"]
    }
    assert verify(client, r1)["effectiveUntil"] == second["effectiveAt"]
    verify(client, r2, s1, "another", 404)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.selection").fetchone() == (3,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)


def test_quality_rejection_and_read_revocation_preserve_supply(client, db):
    binding, x, base = setup(client, db, {"quality": q.TEST | {"stage": "publication"}})
    one = adopt(client, binding, x, base)
    first = prepare(client, x, one["content"])
    assert first["missing"] == {}
    active = choose(client, first["manifest"]["release"])
    assert active["evidence"][0]["judgment"]
    s1 = active["selection"]
    two = adopt(client, binding, x, base, "bc", one["selection"])
    bad = prepare(client, x, two["content"], s1)
    assert bad["missing"] == {two["content"]: ["quality_failed"]}
    assert (
        choose(client, bad["manifest"]["release"], s1, status=409)["reason"]
        == "quality_failed"
    )
    g.change(client, two["grant"], None)
    choose(client, bad["manifest"]["release"], s1, status=404)
    assert current(db, x)[0] == UUID(s1)


def test_competing_selections_and_transaction_failure(client, db):
    binding, x, base = setup(client, db)
    one = adopt(client, binding, x, base)
    r = prepare(client, x, one["content"])["manifest"]["release"]
    first = choose(client, r)["selection"]
    refs = [
        prepare(client, x, one["content"], first)["manifest"]["release"]
        for _ in range(2)
    ]

    def reject(_):
        raise ValueError("receipt")

    with pytest.raises(ValueError, match="receipt"):
        publication.publish(
            db,
            g.ctx("viewer"),
            reject,
            ref=UUID(refs[0]),
            expected=UUID(first),
            approval="failed",
        )
    assert current(db, x)[0] == UUID(first)
    verify(client, refs[0], first, "failed", 404)

    def switch(ref):
        return client.post(
            f"/api/v1/releases/{ref}/selections",
            headers={"Authorization": "Bearer viewer"},
            json={
                "purpose": "use",
                "domain": "A",
                "scope": ["batch"],
                "approval": "next",
                "expectedSelection": first,
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        win, lose = sorted(pool.map(switch, refs), key=lambda r: r.status_code)
    assert (win.status_code, lose.status_code) == (201, 409)
    chosen = win.json()
    assert chosen["number"] == 2 and lose.json()["reason"] == "selection_conflict"
    other = next(r for r in refs if r != chosen["manifest"]["release"])
    choose(client, other, chosen["selection"], "changed", 409)
    assert current(db, x)[:2] == (UUID(chosen["selection"]), 2)


def test_publication_approval_is_content_and_requirement_specific(client, db):
    binding, x, base = setup(
        client,
        db,
        {"quality": q.TEST | {"stage": "publication", "requireApproval": True}},
        ACTIONS + ["assess_quality", "approve_quality"],
    )
    one = adopt(client, binding, x, base)
    c = one["content"]
    doc = prepare(client, x, c)
    assert doc["missing"] == {c: ["approval_required"]}
    r = doc["manifest"]["release"]
    choose(client, r, status=409)
    fixed = one | {"requirement": base["requirement"]}
    observed = j.assess(client, fixed, stage="publication")["judgment"]
    choose(client, r, status=409, quality={c: observed})
    approved = j.assess(client, fixed, stage="publication", prior=observed)["judgment"]
    first = choose(client, r, quality={c: approved})
    assert first["evidence"][0]["approval"] == approved
    # 从真实选择定位放行判断。未领取的承诺仍是模型依赖，不能把判断计成一次交付。
    t.l.authorize(client)
    evidence = first["evidence"][0]["judgment"]
    hidden = quality_trace.trace(client, evidence)["items"][0]
    assert "quality" not in hidden and hidden["approval"] == approved
    quality_trace.verify(client, x)
    decision = quality_trace.trace(client, evidence)["items"][0]
    assert decision["stage"] == "publication" and decision["verdict"] == "passed"
    obs = decision["quality"]["observation"]
    assert [obs[k] for k in ("total", "passed", "failed", "unknown", "unchecked")] == [
        2,
        1,
        1,
        0,
        0,
    ]
    assert t.l.trace(client, r, "release")["matched"] == 0
    model = base["modelRevision"]
    new = e.revision(client, db, model, a.MODEL)
    e.permit(client, new, model)
    assert e.collect(client, new, model)[r]["selection"] == first["selection"]
    # 授权新用途只能准备候选，原用途的批准不可移用。
    permit(client, x, actions=ACTIONS, purpose="other")
    g.grant(
        client,
        "submission",
        one["source"],
        a.PERMIT | {"includeIn": [x]},
        token="viewer",
        purpose="other",
    )
    other = prepare(client, x, c, purpose="other")
    assert other["missing"] == {c: ["rule_inapplicable"]}
    denied = post(
        client,
        f"releases/{other['manifest']['release']}/selections",
        {
            "purpose": "other",
            "approval": "fresh",
            "expectedSelection": None,
            "quality": {c: approved},
        },
        token="viewer",
        status=409,
    )
    assert denied["reason"] == "judgment_inapplicable"
    assert current(db, x)[0] == UUID(first["selection"])
    next_ref = prepare(client, x, c, first["selection"])["manifest"]["release"]
    a.change(client, x, base, {})
    assert (
        choose(client, next_ref, first["selection"], status=409)["reason"]
        == "requirement_conflict"
    )
    assert verify(client, r) == first


def test_product_successor_uses_same_scope_and_asset_keeps_roles(client, db):
    binding, model, x, _, base = t.prepare(client, db)
    permit(client, x)
    one = adopt(client, binding, x, base)
    c = one["content"]
    asset = t.call(client, "assets", assetKey="pair", composition=t.composition(x, x))[
        "asset"
    ]
    permit(client, asset, "asset")
    data = prepare(
        client,
        x,
        None,
        target={"kind": "asset", "ref": asset, "version": 1},
        items=[{"port": name, "content": c} for name in ("two", "one")],
    )
    fixed = choose(client, data["manifest"]["release"])
    assert [(i["port"], i["ordinal"]) for i in fixed["manifest"]["items"]] == [
        ("one", 0),
        ("two", 1),
    ]
    assert len(fixed["evidence"]) == 1

    value = t.terms(t.service(client, model), x)
    value["scopes"] = [
        {"purpose": "use", "recipient": "consumer", "validFrom": "2020-01-01T00:00:00Z"}
    ]
    ref = t.call(client, "products", serviceKey="s", commitment=value)["product"]
    t.grant(client, "product", ref, "manage_product")
    permit(client, ref, "product")

    def candidate(version, prev=None, status=201):
        return prepare(
            client,
            x,
            None,
            prev,
            target={"kind": "product", "ref": ref, "version": version},
            items=[{"port": "out", "content": c}],
            status=status,
        )

    first = choose(client, candidate(1)["manifest"]["release"])
    t.call(
        client,
        f"products/{ref}/changes",
        200,
        action="revise",
        expectedVersion=1,
        commitment=value | {"responsible": "next"},
    )
    candidate(2, status=409)
    s1 = first["selection"]
    second = choose(client, candidate(2, s1)["manifest"]["release"], s1)
    assert second["number"] == 2 and second["manifest"]["target"]["version"] == 2
    assert (
        verify(client, first["manifest"]["release"])["manifest"]["target"]["version"]
        == 1
    )
    new = e.revision(client, db, model, a.MODEL)
    e.permit(client, model, new)
    e.compare(client, new, model, status=403)
    t.l.authorize(client)
    rows = e.collect(client, new, model)
    assert rows[second["manifest"]["release"]]["selection"] == second["selection"]
    assert rows[second["manifest"]["release"]]["operations"] == [
        {"action": "read", "path": ["v"]}
    ]
    assert first["manifest"]["release"] not in rows
    t.retire.permit(client, value["contractRevision"])
    impact = t.retire.decide(client, value["contractRevision"], appliesTo="binding")[
        "impact"
    ]
    assert impact["releases"] == 1
    assert [
        i["selection"] for i in impact["items"] if i["action"] == "switch_release"
    ] == [second["selection"]]


def test_required_representation_and_release_scope(client, db):
    binding, x, base = setup(client, db, {"independent": True})
    one = adopt(client, binding, x, base, copyUntil="2099-01-01T00:00:00Z")
    c = one["content"]
    with db.transaction() as tx:
        rep = str(
            tx.execute(
                "SELECT id FROM storage.representation WHERE content_id=%s AND active",
                (c,),
            ).fetchone()[0]
        )
    prepare(client, x, c, supply=WINDOW | {"recipient": "other"}, status=404)
    prepare(client, x, c, representation=rep, status=422)
    doc = prepare(client, x, c, representation=rep, retainUntil="2090-01-01T00:00:00Z")
    assert doc["manifest"]["items"][0]["representation"] == rep
    assert choose(client, doc["manifest"]["release"])["manifest"] == doc["manifest"]


def test_inadequate_retention_cannot_create_copy_or_supply(client, db):
    binding, x, base = setup(client, db)
    one = adopt(client, binding, x, base)
    c = one["content"]
    expired = prepare(
        client, x, c, supply=WINDOW | {"validUntil": "2020-01-01T00:00:00Z"}, status=409
    )
    assert expired["reason"] == "release_expired"
    doc = prepare(client, x, c, retainUntil="2090-01-01T00:00:00Z")
    assert doc["missing"] == {c: ["independent_copy_required"]}
    assert (
        choose(client, doc["manifest"]["release"], status=409)["reason"]
        == "independent_copy_required"
    )
    with db.transaction() as tx:
        assert not tx.execute(
            "SELECT 1 FROM storage.representation WHERE content_id=%s", (c,)
        ).fetchone()
    assert current(db, x)[0] is None
