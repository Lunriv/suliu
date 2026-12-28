"""04.3 固定同一前态对照用途。观察可以复用，批准、采用权和取证权各自核定。"""

from datetime import UTC, datetime, timedelta
from shutil import copyfile
from uuid import UUID

from suliu import storage
from suliu.migrate import MIGRATIONS, upgrade

from . import test_adoption as a
from . import test_corrections as c
from . import test_governance as g
from . import test_migration as m
from . import test_quality as q
from . import test_revision_adoption as r
from .test_adoption_upgrade import copy_history
from .test_lineage import authorize, stop, trace
from .test_service import get

base_db = a.base_db
db = a.db
client = g.client
legacy_db = r.legacy_db


def assess(
    client,
    version,
    *,
    purpose="use",
    stage="adoption",
    token="viewer",
    prior=None,
    status=201,
):
    body = {
        "content": version["content"],
        "requirement": version["requirement"],
        "stage": stage,
        "action": "assess_quality",
    }
    if prior:
        body.update(action="approve_quality", prior=prior, basis="checked")
    return a.post(
        client,
        "judgments",
        {"purpose": purpose, "judgment": body},
        token=token,
        status=status,
    )


def reviewer(
    client, x, *refs, purpose="use", actions=("assess_quality", "approve_quality")
):
    g.grant(client, "dataset", x, {"actions": actions}, token="viewer", purpose=purpose)
    for ref in refs:
        g.grant(
            client,
            "submission",
            ref,
            a.PERMIT | {"includeIn": [x]},
            token="viewer",
            purpose=purpose,
        )


def test_purpose_pair_and_independent_verdict(client, db, monkeypatch):
    model = a.MODEL | {"fields": {"v": c.TEXT | {"required": False}}}
    binding, revision = a.setup(client, db, model)
    source = q.submit(client, binding, [{"v": "a"}, {}], count=2)["submission"]
    rules = [
        q.TEST | {"acceptLowerBound": True},
        q.TEST | {"purpose": "strict", "requireApproval": True},
    ]
    x, base = a.create(client, revision, rules={"quality": rules})
    a.permit(client, source, x)
    g.grant(
        client,
        "dataset",
        x,
        {"actions": ["adopt", "assess_quality", "approve_quality"]},
        purpose="strict",
    )
    g.grant(
        client, "submission", source, a.PERMIT | {"includeIn": [x]}, purpose="strict"
    )
    candidate = base | {"parts": [a.part(source)]}

    def choose(purpose, status):
        return a.post(
            client,
            f"datasets/{x}/adoptions",
            {"purpose": purpose, "candidate": candidate},
            token="user",
            status=status,
        )

    assert choose("strict", 409)["reason"] == "insufficient_evidence"
    with db.transaction() as tx:
        assert not storage.current_selections(tx, UUID(x))
        assert tx.execute("SELECT count(*) FROM storage.revision").fetchone() == (0,)
    first = choose("use", 201)
    reviewer(client, x, source, actions=["assess_quality"])
    ops = get(client, "capabilities", token="viewer")["operations"]
    assert [o["operation"] for o in ops] == ["assess_quality"]
    calls = q.reads(monkeypatch)
    strict = assess(client, first, purpose="strict", token="user")
    assert (
        strict["verdict"] == "insufficient_evidence"
        and strict["observation"]["unknown"] == 1
    )
    assert strict["gaps"] == ["unknown"] and not strict["approvalRequired"]
    assert strict["rates"] == {"checked": 1, "decidable": 0.5, "lower": 0.5, "upper": 1}
    assert (
        assess(
            client,
            first,
            purpose="strict",
            token="user",
            prior=strict["judgment"],
            status=409,
        )["reason"]
        == "judgment_inapplicable"
    )
    current = assess(client, first)
    assert (
        current["verdict"] == "passed"
        and current["evidence"] == strict["evidence"] == first["judgment"]
    )
    assert not calls and current["rechecked"] == 0 and current["inherited"] == 2
    assert "predicate" not in str(current) and source not in str(current)
    a.post(
        client,
        f"datasets/{x}/adoptions",
        {
            "purpose": "use",
            "candidate": candidate | {"expectedSelection": first["selection"]},
        },
        token="viewer",
        status=404,
    )
    with db.transaction() as tx:
        assert str(storage.current_selections(tx, UUID(x))[""][0]) == first["selection"]
        assert (
            tx.execute("""SELECT j.verdict, a.purpose,a.identity_context->>'subject',j.observation->>'prior'
                      FROM governance.judgment j JOIN governance.audit a ON a.id=j.decision_id ORDER BY j.assessed_at""").fetchall()
            == [
                ("passed", "use", "user", None),
                ("insufficient_evidence", "strict", "user", first["judgment"]),
                ("passed", "use", "viewer", strict["judgment"]),
            ]
        )


def test_fixed_approval_is_scoped_and_revocable(client, db, monkeypatch):
    binding, revision = a.setup(client, db)
    source = a.submit_values(client, binding, "ab")
    x, base = a.create(client, revision, rules={"quality": q.TEST})
    a.permit(client, source, x)
    first = a.adopt(client, x, base, a.part(source))
    other = a.adopt(
        client,
        x,
        base | {"expectedSelection": first["selection"]},
        a.part(source, positions=[0]),
    )
    reviewer(client, x, source)
    rule = q.TEST | {"requireApproval": True}
    terms = {
        "quality": [rule, rule | {"stage": "publication"}, rule | {"purpose": "other"}]
    }
    base = a.change(client, x, base | {"expectedSelection": other["selection"]}, terms)
    fixed = base | {"content": first["content"]}
    calls = q.reads(monkeypatch)
    assert a.adopt(client, x, fixed, status=409)["reason"] == "approval_required"
    a.adopt(client, x, fixed | {"approval": "inline"}, status=404)
    passed = assess(client, fixed)
    assert passed["approvalRequired"] and passed["evidence"] == first["judgment"]
    assert (
        assess(
            client, fixed, stage="publication", prior=passed["judgment"], status=409
        )["reason"]
        == "judgment_inapplicable"
    )
    publication = assess(client, fixed, stage="publication")
    wrong = assess(client, fixed, stage="publication", prior=publication["judgment"])
    assert (
        a.adopt(client, x, fixed | {"approval": wrong["judgment"]}, status=409)[
            "reason"
        ]
        == "judgment_inapplicable"
    )
    approved = assess(client, fixed, prior=passed["judgment"])
    assert not approved["approvalRequired"] and approved["prior"] == passed["judgment"]
    use = fixed | {"approval": approved["judgment"]}
    assert (
        a.adopt(client, x, use | {"content": other["content"]}, status=409)["reason"]
        == "judgment_inapplicable"
    )
    g.grant(client, "dataset", x, {"actions": ["adopt"]}, purpose="other")
    assert (
        a.post(
            client,
            f"datasets/{x}/adoptions",
            {"purpose": "other", "candidate": use},
            token="user",
            status=409,
        )["reason"]
        == "judgment_inapplicable"
    )
    new = a.adopt(client, x, use)
    assert new["approval"] == approved["judgment"] and not calls
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT j.basis_id,p.basis_id,p.observation FROM governance.judgment j
                       JOIN governance.judgment p ON p.id=j.basis_id WHERE j.id=%s""",
            (new["judgment"],),
        ).fetchone() == (UUID(approved["judgment"]), UUID(passed["judgment"]), None)
    new_base = a.change(client, x, use | {"expectedSelection": new["selection"]}, terms)
    assert a.adopt(client, x, new_base, status=409)["reason"] == "judgment_inapplicable"
    assert assess(client, fixed, status=409)["reason"] == "requirement_conflict"
    authorize(client)
    stop(client, source)
    assess(client, new_base, status=404)
    assert not calls


def test_approval_follows_real_patch_and_migration(client, db):
    binding, x, base = c.setup(client, db)
    rule = {
        "purpose": "use",
        "predicate": {"path": ["code"], "value": "a"},
        "minimumPercent": 50,
        "requireApproval": True,
    }
    base = a.change(client, x, base, {"quality": rule})
    revision = base["modelRevision"]
    new = m.signed(
        client,
        db,
        revision,
        c.DESC | {"fields": c.DESC["fields"] | {"code": c.TEXT | {"label": "new"}}},
    )
    reviewer(
        client,
        x,
        actions=["adopt", "approve_quality", "assess_quality", "manage_dataset"],
    )
    g.grant(client, "revision", new, {"actions": ["bind"]}, token="viewer")
    source = c.send(
        client,
        binding,
        "append",
        [c.row("a"), c.row("a")],
        [c.identity("k"), c.identity("j")],
    )["submission"]
    patch = c.send(
        client,
        binding,
        "patch",
        [[{"path": ["code"], "value": "b"}]],
        [c.identity("j", 2, 1)],
    )["submission"]
    until = (datetime.now(UTC) + timedelta(minutes=40)).isoformat()
    for ref, op in [(source, "append"), (patch, "patch")]:
        g.grant(
            client,
            "submission",
            ref,
            a.PERMIT
            | {
                "read": c.FIELDS,
                "copyUntil": until,
                "corrections": [op],
                "includeIn": [x],
                "combineIn": [x],
            },
            token="viewer",
        )

    def adopt(candidate, status=201):
        return a.post(
            client,
            f"datasets/{x}/adoptions",
            {"purpose": "use", "candidate": base | candidate},
            token="viewer",
            status=status,
        )

    one = adopt({"parts": [a.part(source)], "approval": "inline"})
    candidate = {"expectedSelection": one["selection"], "correction": patch}
    assert adopt(candidate, 409)["reason"] == "approval_required"
    adopt(candidate | {"approval": one["approval"]}, 422)
    two = adopt(candidate | {"approval": "inline"})
    assert q.proof(db, two)["rechecked"] == 1
    verified = assess(client, two)
    assert (
        verified["observation"]["failed"] == 1
        and verified["evidence"] == two["judgment"]
    )
    migration = {
        "expectedSelection": two["selection"],
        "migration": {"content": two["content"]},
        "modelRevision": new,
    }
    assert adopt(migration, 409)["reason"] == "approval_required"
    three = adopt(migration | {"approval": "inline"})
    assert q.proof(db, three)["evidence_ref"] == two["judgment"]
    assert len({v["approval"] for v in (one, two, three)}) == 3
    assert assess(client, three)["observation"] == verified["observation"]
    authorize(client)
    g.grant(
        client,
        "dataset",
        x,
        {"actions": ["verify_quality"]},
        token="viewer",
        purpose="govern",
    )

    def history(version):
        return trace(
            client,
            version["selection"],
            "selection",
            granularity="quality",
            direction="backward",
        )

    migrated = history(three)
    item = migrated["items"][0]
    assert migrated["modelRevision"] == new and item["evidence"] == two["judgment"]
    assert item["approval"] == three["approval"] and item["quality"]["rechecked"] == 0
    corrected = history(two)
    item = corrected["items"][0]
    assert (
        set(corrected["submissions"]) == {source, patch}
        and corrected["modelRevision"] == revision
    )
    assert item["prior"] == one["judgment"] and item["quality"]["rechecked"] == 1
    assert history(one)["items"][0]["quality"]["rechecked"] == 2
    with db.transaction() as tx:
        assert (
            tx.execute("""SELECT count(*) FROM storage.adoption s JOIN governance.judgment p
           ON p.basis_id=s.judgment_id AND p.kind='approval' AND p.decision_id=s.decision_id""").fetchone()
            == (3,)
        )
        assert tx.execute("SELECT count(*) FROM storage.revision").fetchone() == (3,)


def test_method_change_and_rule_replacement_during_assessment(client, db, monkeypatch):
    binding, revision = a.setup(client, db)
    source = a.submit_values(client, binding, "aa")
    x, base = a.create(client, revision, rules={"quality": q.TEST})
    a.permit(client, source, x)
    first = a.adopt(client, x, base, a.part(source))
    reviewer(client, x, source)
    changed = q.TEST | {
        "predicate": {"path": ["v"], "value": "b"},
        "requireApproval": True,
    }
    current = a.change(client, x, first, {"quality": changed})
    original = a.datasets.observe
    latest = {}

    def replace(*args):
        result = original(*args)
        latest.update(a.change(client, x, current, {"quality": changed}))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(a.datasets, "observe", replace)
        assert assess(client, current, status=409)["reason"] == "requirement_conflict"
    failed = assess(client, latest)
    assert failed["verdict"] == "quality_failed" and failed["rechecked"] == 2
    assert (
        assess(client, latest, prior=failed["judgment"], status=409)["reason"]
        == "judgment_inapplicable"
    )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM governance.judgment").fetchone() == (2,)
    a.post(
        client,
        f"targets/{x}/changes",
        {
            "purpose": "use",
            "kind": "dataset",
            "action": "replace_requirements",
            "expectedRequirement": latest["requirement"],
            "requirements": {"quality": [q.TEST, changed]},
        },
        token="user",
        status=422,
    )


def test_upgrade_0013_adopted_evidence(client, db, legacy_db, tmp_path):
    binding, revision = a.setup(client, db)
    source = a.submit_values(client, binding, "ab")
    x, base = a.create(client, revision, rules={"quality": q.TEST})
    a.permit(client, source, x)
    first = a.adopt(client, x, base, a.part(source))
    reviewer(client, x, source)
    with db.transaction() as tx:
        tx.execute(
            """UPDATE storage.requirement SET rules=rules #- '{quality,stage}' #- '{quality,require_approval}'"""
        )
    for path in sorted(MIGRATIONS.glob("*.sql"))[:13]:
        copyfile(path, tmp_path / path.name)
    assert len(upgrade(legacy_db, tmp_path)) == 13
    copy_history(db, legacy_db, managed=True)
    assert upgrade(legacy_db) == [
        "0014_quality_decisions.sql",
        "0015_mapping.sql",
        "0016_identity_link.sql",
        "0017_service_targets.sql",
        "0018_release_selection.sql",
        "0019_supply_delivery.sql",
        "0020_supply_stop.sql",
        "0021_disposition.sql",
        "0022_membership_basis.sql",
        "0023_file_exchange.sql",
        "0024_exchange_evidence.sql",
        "0025_computation.sql",
        "0026_processing.sql",
        "0027_combination_use.sql",
        "0028_output_scope.sql",
        "0029_virtual.sql",
        "0030_production.sql",
        "0031_result_delivery.sql",
        "0032_runtime.sql",
        "0033_retrieval.sql",
        "0034_analysis.sql",
        "0035_feedback.sql",
        "0036_metered_execution.sql",
        "0037_affected_outputs.sql",
        "0038_schema_observation.sql",
        "0039_binding_observation.sql",
        "0040_source_progress.sql",
        "0041_delivery_destination.sql",
    ]
    assert not upgrade(legacy_db)
    settings = db.settings.model_copy(
        update={"database_url": type(db.settings.database_url)(legacy_db)}
    )
    with a.running_server(settings, a.service_app) as api:
        check = assess(api, first)
        assert check["evidence"] == first["judgment"] and check["rechecked"] == 0
        active = a.adopt(
            api,
            x,
            base
            | {"expectedSelection": first["selection"], "content": first["content"]},
        )
        assert active["judgment"] != first["judgment"] and active["approval"] is None


def test_withdrawn_original_observation_is_not_reused(client, db, monkeypatch):
    binding, revision = a.setup(client, db)
    source = a.submit_values(client, binding, "aa")
    x, base = a.create(client, revision, rules={"quality": q.TEST})
    a.permit(client, source, x)
    first = a.adopt(client, x, base, a.part(source))
    second = a.adopt(
        client, x, base | {"expectedSelection": first["selection"]}, a.part(source)
    )
    reviewer(client, x, source)
    authorize(client)
    assert q.proof(db, second)["evidence_ref"] == first["judgment"]
    stop(client, first["content"], kind="content")
    calls = q.reads(monkeypatch)
    current = assess(client, second)
    assert current["rechecked"] == 2 and current["evidence"] == current["judgment"]
    assert len(calls) == 1
    assess(client, first, status=404)
    assert len(calls) == 1


def test_publication_only_does_not_gate_adoption_or_grant_access(client, db):
    binding, revision = a.setup(client, db)
    source = a.submit_values(client, binding, "a")
    x, base = a.create(
        client, revision, rules={"quality": q.TEST | {"stage": "publication"}}
    )
    a.permit(client, source, x, actions=["process"])
    first = a.adopt(client, x, base, a.part(source))
    assert first["judgment"] is None
    reviewer(client, x)
    assess(client, first, stage="publication", status=404)
    g.grant(client, "submission", source, a.PERMIT | {"includeIn": [x]}, token="viewer")
    assert assess(client, first, status=409)["reason"] == "rule_inapplicable"
    publication = assess(client, first, stage="publication")
    assert publication["verdict"] == "passed" and publication["rechecked"] == 1
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
