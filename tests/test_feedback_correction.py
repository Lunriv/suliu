"""B 不要求交付。只有 P2 的真实更正权限和有效前态能产生新采用。"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from suliu.operations_task_api import RepeatRequest

from . import test_adoption as a
from . import test_corrections as c
from . import test_feedback as f
from . import test_governance as g
from . import test_revision_adoption as revisions
from . import test_runtime as work
from . import test_runtime_maintenance as maintenance
from .test_service import get

base_db = a.base_db
db = a.db
client = g.client


def test_review_before_correction_without_delivery(client, db):
    binding, x, base = c.setup(client, db)
    source = f.proof_source(client)
    initial = c.send(client, binding, "append", [c.row("k")], [c.identity("k")])[
        "submission"
    ]
    revisions.permit(client, initial, x, "append")
    first = a.adopt(client, x, base, a.part(initial))
    patch = c.send(
        client,
        binding,
        "patch",
        [[{"path": revisions.LABEL, "value": "new"}]],
        [c.identity("k", 2, 1)],
    )["submission"]
    with db.transaction() as tx:
        prior = tx.execute(
            """SELECT id FROM governance.grant_record
               WHERE subject='user' AND permissions->'actions' ? 'register_dataset'"""
        ).fetchone()[0]
    g.change(client, str(prior), None)
    g.grant(client, "domain", None, {"actions": ["submit_feedback", "review_feedback"]})
    proof = {
        "kind": "correction",
        "dataset": x,
        "previous": first["selection"],
        "correction": patch,
        "basis": "revised",
        "observedAt": datetime.now(UTC).isoformat(),
    }
    (ref,), _ = f.stage(client, source, [proof])
    f.verify(client, ref, status=404)
    revisions.permit(client, patch, x, "patch", fields=[revisions.LABEL])
    candidate = base | {"correction": patch, "expectedSelection": first["selection"]}
    pending = f.verify(client, ref, status=409, action="adopt", candidate=candidate)
    assert pending["reason"] == "correction_not_pending"
    reviewed = f.verify(client, ref)
    assert reviewed["previous"] == first["selection"] and reviewed["assessment"]
    status = get(client, "materials/" + ref)
    assert (
        status["status"] == "verified"
        and status["assessment"] == reviewed["assessment"]
    )
    assert "impact" not in status and "refreshed" not in status
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (1,)
    completed = f.verify(client, ref, action="adopt", candidate=candidate)
    assert "impact" not in completed
    adopted = completed["adoption"]
    assert adopted["selection"] != first["selection"]
    status = get(client, "materials/" + ref)
    assert (
        status["status"] == "adopted" and status["selectionRef"] == adopted["selection"]
    )
    assert "impact" not in status and "refreshed" not in status
    f.verify(client, ref, status=409, action="adopt", candidate=candidate)
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT a.previous_id,r.correction_id FROM ingestion.correction_adoption c
               JOIN storage.adoption a ON a.id=c.adoption_id
               JOIN storage.revision r ON r.id=a.revision_id WHERE c.material_id=%s""",
            (ref,),
        ).fetchone() == (UUID(first["selection"]), UUID(patch))
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)


def current_origin(client, db, **validity):
    binding, x, base = c.setup(client, db)
    other = a.create(client, base["modelRevision"], key="Y")
    with db.transaction() as tx:
        grants = tx.execute(
            """SELECT id FROM governance.grant_record WHERE subject='user' AND closed_at IS NULL
               AND (dataset_id=%s OR permissions->'actions' ? 'register_dataset')""",
            (x,),
        ).fetchall()
    for (ref,) in grants:
        g.change(client, str(ref), None)
    g.grant(
        client,
        "domain",
        None,
        {"actions": [*work.RIGHTS, "submit_feedback", "review_feedback"]},
    )
    g.grant(
        client,
        "dataset",
        x,
        revisions.TARGET
        | {"recipient": "user", "actions": ["adopt", "verify_delivery"]},
    )
    original = c.send(
        client, binding, "append", [c.row("k")], [c.identity("k")], **validity
    )["submission"]
    until = (datetime.now(UTC) + timedelta(minutes=40)).isoformat()

    def permit(ref, action, fields):
        a.permit(
            client,
            ref,
            x,
            other[0],
            read=fields,
            actions=["process", "receipt", "assess"],
            describe=fields,
            disclose=fields,
            recipient="user",
            corrections=[action],
            allowPartial=True,
            referenceUntil=until,
            copyUntil=until,
        )

    permit(original, "append", c.FIELDS)
    first = a.adopt(client, x, base, a.part(original))
    request = maintenance.maintain(("copy", original, other, None))
    request["evaluation"]["inputs"][0]["target"] = {"kind": "dataset", "ref": x}
    request["evaluation"]["definition"]["nodes"][0]["ports"][0]["outputs"] = [
        {"key": name, "expr": [name]} for name in c.DESC["fields"]
    ]
    return binding, x, base, request, first, permit


def current_request(client, db):
    binding, x, base, request, first, permit = current_origin(client, db)
    patch = c.send(
        client,
        binding,
        "patch",
        [[{"path": revisions.LABEL, "value": "new"}]],
        [c.identity("k", 2, 1)],
    )["submission"]
    permit(patch, "patch", [revisions.LABEL])
    candidate = base | {"correction": patch, "expectedSelection": first["selection"]}
    return x, request, candidate


@pytest.mark.parametrize("changed", ["material", "correction", "dataset"])
def test_replaced_authority_cannot_apply_an_inaccessible_review(client, db, changed):
    dataset, _, candidate = current_request(client, db)
    source = f.proof_source(client)
    proof = {
        "kind": "correction",
        "dataset": dataset,
        "previous": candidate["expectedSelection"],
        "correction": candidate["correction"],
        "basis": "superseding correction",
        "observedAt": datetime.now(UTC).isoformat(),
    }
    (ref,), reader = f.stage(client, source, [proof])
    f.verify(client, ref)
    target = {
        "material": ("id", reader),
        "correction": ("submission_id", candidate["correction"]),
        "dataset": ("dataset_id", dataset),
    }
    key, value = target[changed]
    with db.transaction() as tx:
        ((grant, permissions),) = tx.execute(
            f"""SELECT id,permissions FROM governance.grant_record
                WHERE subject='user' AND closed_at IS NULL AND {key}=%s""",
            (value,),
        ).fetchall()
    g.change(client, str(grant), permissions)
    get(client, "materials/" + ref, status=404)
    f.verify(client, ref, status=404, action="adopt", candidate=candidate)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (1,)
    (fresh,), _ = f.stage(client, source, [proof])
    f.verify(client, fresh)
    chosen = f.verify(client, fresh, action="adopt", candidate=candidate)
    assert chosen["adoption"]["selection"] != candidate["expectedSelection"]


def test_append_patch_remove_and_empty_follow_real_adoptions_and_full_evaluation(
    client, db
):
    binding, x, base, body, first, permit = current_origin(client, db)
    proofs = f.proof_source(client)
    run = maintenance.launch(client, body)
    original = run["outputs"][0]["resultRef"]
    previous = first["selection"]
    for action, member, identity, expected in [
        ("append", c.row("u"), c.identity("u"), [("k", "old"), ("u", "old")]),
        (
            "patch",
            [{"path": revisions.LABEL, "value": "new"}],
            c.identity("u", 2, 1),
            [("k", "old"), ("u", "new")],
        ),
        ("remove", {}, c.identity("k", 2, 1), [("u", "new")]),
        ("remove", {}, c.identity("u", 3, 2), []),
    ]:
        changed = c.send(client, binding, action, [member], [identity])["submission"]
        permit(changed, action, [revisions.LABEL] if action == "patch" else c.FIELDS)
        proof = {
            "kind": "correction",
            "dataset": x,
            "previous": previous,
            "correction": changed,
            "basis": action,
            "observedAt": datetime.now(UTC).isoformat(),
        }
        (ref,), _ = f.stage(client, proofs, [proof])
        assert f.verify(client, ref)["previous"] == previous
        candidate = base | {"expectedSelection": previous, "correction": changed}
        corrected = f.verify(client, ref, action="adopt", candidate=candidate)
        assert corrected["impact"]["items"] == [
            {"taskRef": run["taskRef"], "runRef": run["runRef"], "port": "copy"}
        ]
        previous = corrected["adoption"]["selection"]
        run = maintenance.continue_with(client, run, body)
        output = run["outputs"][0]
        assert not output["reused"]
        actual = maintenance.collect(client, output["resultRef"])
        evaluation = body["evaluation"] | {"outputs": [{"key": "copy"}]}
        direct = f.put(client, "evaluations", {"evaluation": evaluation})["outputs"][0]
        assert direct["coverage"] == "complete" and direct["rows"] == actual
        assert sorted((row["code"], row["meta"]["label"]) for row in actual) == expected
    assert maintenance.collect(client, original)[0]["meta"]["label"] == "old"
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM ingestion.correction_adoption"
        ).fetchone() == (4,)
        assert tx.execute(
            "SELECT count(*) FROM computation.maintenance"
        ).fetchone() == (5,)


def test_reviewed_overlapping_corrections_preserve_old_delivery_and_known_cutoff(
    client, db
):
    def date(day):
        return datetime(2025, 1, day, tzinfo=UTC).isoformat()

    binding, dataset, base, body, first, permit = current_origin(
        client, db, validFrom=date(1), validUntil=date(11)
    )
    source = f.proof_source(client)
    spec = body["evaluation"] | {"outputs": [{"key": "copy"}]}
    target = spec["inputs"][0]["target"]

    def read(day, known=None):
        spec["inputs"][0]["target"] = target | {"validAt": date(day), "knownAt": known}
        response = f.put(client, "evaluations", {"evaluation": spec})
        (member,) = response["outputs"][0]["rows"]
        return member["meta"]["label"], "deliveries/" + response["deliveryRef"]

    def apply(previous, version, left, right):
        change = c.send(
            client,
            binding,
            "patch",
            [[{"path": revisions.LABEL, "value": str(version)}]],
            [c.identity("k", version, version - 1)],
            validFrom=date(left),
            validUntil=date(right),
        )["submission"]
        permit(change, "patch", [revisions.LABEL])
        proof = {
            "kind": "correction",
            "dataset": dataset,
            "previous": previous,
            "correction": change,
            "basis": "period",
            "observedAt": datetime.now(UTC).isoformat(),
        }
        (ref,), _ = f.stage(client, source, [proof])
        f.verify(client, ref)
        candidate = base | {"correction": change, "expectedSelection": previous}
        return f.verify(client, ref, action="adopt", candidate=candidate)["adoption"]

    second = apply(first["selection"], 2, 4, 7)
    value, path = read(6)
    assert value == "2"
    delivered = get(client, path)
    cutoff = second["adoptedAt"]
    apply(second["selection"], 3, 6, 9)
    days = (3, 4, 6, 7, 9)
    assert [read(day)[0] for day in days] == ["old", "2", "3", "3", "old"]
    assert [read(day, cutoff)[0] for day in days] == ["old", "2", "2", "old", "old"]
    assert get(client, path) == delivered


def test_queued_current_does_not_advance_over_an_intervening_correction(client, db):
    x, body, candidate = current_request(client, db)
    request = maintenance.WorkRequest.model_validate(maintenance.budgets.CONTEXT | body)
    manager = maintenance.Operations(db)
    ticket, _ = manager.register(g.ctx(), request, maintenance.Ticket.model_validate)
    a.adopt(client, x, candidate)
    manager.perform(ticket.taskRef, ticket.runRef)
    status = get(client, f"tasks/{ticket.taskRef}")
    assert status["status"] == "failed" and status["reason"] in (
        "selection_conflict",
        "input_boundary_changed",
    ), status
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (2,)


def test_current_correction_returns_only_true_maintenance_dependencies_then_refreshes(
    client, db
):
    x, body, candidate = current_request(client, db)
    prior = maintenance.launch(client, body)
    collected = f.put(
        client,
        "deliveries",
        {"kind": "result", "resultRef": prior["outputs"][0]["resultRef"]},
    )
    original = collected["outputs"][0]["rows"]
    assert original[0]["meta"]["label"] == "old"
    source = f.proof_source(client)
    path = "deliveries/" + collected["deliveryRef"]
    terms = f.put(
        client, path + "/feedback", {"terms": f.terms(source, "L2")}, status=201
    )
    proof = {
        "kind": "correction",
        "dataset": x,
        "previous": candidate["expectedSelection"],
        "correction": candidate["correction"],
        "basis": "correction",
        "observedAt": datetime.now(UTC).isoformat(),
    }
    # 一次提交可含两种材料，核对更正不会顺带核销签收或使用。
    (ref, receipt), _ = f.stage(client, source, [proof, f.observation(terms)])
    f.verify(client, ref)
    assert get(client, path)["feedback"]["verified"] == ["L0"]
    assert f.verify(client, receipt)["feedback"]["missing"] == ["L2"]
    # 另一次委托在处理前取消，仍在采用的直接依赖不应从影响范围消失。
    body["evaluation"]["outputs"][0]["adopt"]["previous"] = prior["outputs"][0][
        "selectionRef"
    ]
    pending = RepeatRequest.model_validate(
        maintenance.budgets.CONTEXT
        | {
            "expectedRun": prior["runRef"],
            "evaluation": body["evaluation"],
            "expiresAt": body["expiresAt"],
        }
    )
    recent = maintenance.Operations(db).repeat(
        g.ctx(), UUID(prior["taskRef"]), pending, maintenance.Ticket.model_validate
    )
    cancelled = f.put(
        client,
        f"tasks/{recent.taskRef}/cancellations",
        {"runRef": str(recent.runRef), "basis": "withdrawn"},
    )
    assert cancelled["stopped"]
    feedback = f.verify(client, ref, action="adopt", candidate=candidate)
    assert feedback["impact"] == {
        "items": [
            {"taskRef": prior["taskRef"], "runRef": str(recent.runRef), "port": "copy"}
        ],
        "truncated": False,
    }
    material = "materials/" + ref
    before = get(client, material)
    assert before["status"] == "adopted" and before["impact"] == feedback["impact"]
    assert before["refreshed"] == {"items": [], "truncated": False}
    current = maintenance.continue_with(
        client, prior | {"runRef": str(recent.runRef)}, body
    )
    assert get(client, path)["feedback"]["missing"] == ["L2"]
    assert not current["outputs"][0]["reused"]
    delivered = f.put(
        client,
        "deliveries",
        {"kind": "result", "resultRef": current["outputs"][0]["resultRef"]},
    )
    observed = delivered["outputs"][0]["rows"]
    assert observed[0]["meta"]["label"] == "new"
    refreshed = get(client, material)
    assert refreshed["impact"] == {"items": [], "truncated": False}
    assert refreshed["refreshed"] == {
        "items": [
            {"taskRef": prior["taskRef"], "runRef": current["runRef"], "port": "copy"}
        ],
        "truncated": False,
    }
    check_followup(client, source, terms, delivered["deliveryRef"])
    with db.transaction() as tx:
        assert not maintenance.operations_maintenance.affected(
            tx, g.ctx(), UUID(candidate["expectedSelection"]), 1
        )["items"]
        assert tx.execute(
            """SELECT (SELECT count(*) FROM ingestion.correction_review),
                      (SELECT count(*) FROM ingestion.correction_adoption),
                      (SELECT count(*) FROM governance.audit WHERE action='assess_correction'),
                      (SELECT count(*) FROM storage.adoption),
                      (SELECT count(*) FROM service.delivery),
                      (SELECT count(*) FROM runtime.change_review)"""
        ).fetchone() == (1, 1, 1, 4, 2, 0)
        (role,) = tx.execute(
            """SELECT id FROM governance.grant_record WHERE subject='user' AND closed_at IS NULL
               AND permissions->'actions' ? 'inspect_work'"""
        ).fetchone()
        (original,) = tx.execute(
            """SELECT id FROM governance.grant_record WHERE subject='user'
               AND submission_id=%s AND closed_at IS NULL""",
            (candidate["correction"],),
        ).fetchone()
    g.change(client, str(role), {"actions": ["review_feedback"]})
    reduced = get(client, material)
    assert "impact" not in reduced and "refreshed" not in reduced
    assert reduced["selectionRef"] == refreshed["selectionRef"]
    g.change(client, str(original), None)
    get(client, material, status=404)


def check_followup(client, source, original, delivery):
    """旧版迟到的使用回执不能核实新版效果，负向结果也不会自动立项。"""
    path = "deliveries/" + delivery
    fresh = f.put(client, path + "/feedback", {"terms": f.terms(source)}, status=201)
    assert fresh["versions"] != original["versions"]
    issued = get(client, path)["confirmedAt"]
    previous = "deliveries/" + original["deliveryRef"]
    (late, used, receipt), _ = f.stage(
        client,
        source,
        [
            f.observation(
                original, "use", observedAt=get(client, previous)["confirmedAt"]
            ),
            f.observation(fresh, "use", observedAt=issued),
            f.observation(fresh, observedAt=issued),
        ],
    )
    f.verify(client, late)
    assert get(client, path)["feedback"]["verified"] == ["L0"]
    f.verify(client, used)
    f.verify(client, receipt)
    outcome = f.observation(
        fresh,
        "outcome",
        result="negative",
        windowStart=issued,
        windowEnd=datetime.now(UTC).isoformat(),
        useRef=used,
    )
    (wrong, correct), _ = f.stage(client, source, [outcome | {"useRef": late}, outcome])
    assert f.verify(client, wrong, status=409)["reason"] == "use_unproven"
    assert f.verify(client, correct)["feedback"]["missing"] == []
    assert get(client, previous)["feedback"]["verified"] == ["L0", "L1", "L2"]
