"""02.1/02.2 真实契约换绑、接收、对账和确定版差异。"""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from suliu import datasets, storage
from suliu.model.registry import get_revision

from . import test_adoption as a
from . import test_governance as g
from .test_lineage import authorize, stop
from .test_registry import A, contract, issue, post
from .test_service import get, known, query
from .test_sources import register, submit

base_db = a.base_db
db = a.db
client = g.client
TEXT = {"value": {"type": "text"}}
DESC = {
    "grain": "entry",
    "ordered": False,
    "fields": {
        "code": TEXT,
        "meta": {
            "value": {
                "type": "object",
                "fields": {
                    "label": TEXT | {"nullable": True, "required": False},
                    "unit": TEXT,
                },
            }
        },
        "items": {
            "value": {
                "type": "array",
                "items": {"type": "integer", "minimum": "0", "maximum": "99"},
            }
        },
    },
}
FIELDS = [["code"], ["meta", "label"], ["meta", "unit"], ["items"]]
POLICY = {
    "actions": ["append", "replace", "patch", "remove"],
    "authoritative": True,
    "identity": "source_key",
    "writable": [["meta"], ["meta", "label"], ["items"], ["code"]],
}
DATE = "2024-12-01T00:00:00.000+08:00"


def row(key):
    return {"code": key, "meta": {"unit": "u", "label": "old"}, "items": [1, 2]}


def identity(key, rev=1, previous=None):
    return {"sourceKey": key, "revision": rev, "previousRevision": previous}


def setup(client, db, policy=POLICY, descriptor=DESC):
    old, model = a.setup(client, db, descriptor)
    old_receipt = submit(client, old, [row("old")], count=1, key="old")
    g.grant(
        client,
        "submission",
        old_receipt["submission"],
        {"actions": ["receipt"]},
        token="owner",
        purpose="send",
    )
    prior = old["contractRevision"]
    with db.transaction() as tx:
        definition = str(get_revision(tx, A, UUID(prior)).definition_id)
    g.grant(
        client,
        "definition",
        definition,
        {"actions": ["revise"]},
        token="owner",
        purpose="register",
    )
    body = contract(model, prior)
    body["draft"]["body"]["changes"] = policy
    new = post(client, f"definitions/{definition}/revisions", body, status=201)
    g.grant(
        client,
        "revision",
        new["revision"],
        {"actions": ["issue", "bind"]},
        token="owner",
        purpose="register",
    )
    issue(client, new, previous=prior)
    binding = rebind(client, old, new)
    assert (
        submit(client, old, [row("old")], count=1, key="old", status=200) == old_receipt
    )
    x, candidate = a.create(client, model)
    return binding, x, candidate


def rebind(client, old, new, domain=A):
    g.grant(
        client,
        "source",
        old["source"],
        {"actions": ["rebind"]},
        domain,
        token="owner",
        purpose="register",
    )
    binding = post(
        client,
        f"sources/{old['source']}/bindings",
        {
            "expectedRevision": old["bindingRevision"],
            "contractRevision": new["revision"],
        },
        domain,
        status=201,
    )
    now = datetime.now(UTC)
    post(
        client,
        "grants",
        {
            "purpose": "manage",
            "expectedRevision": None,
            "grant": {
                "subject": "owner",
                "actor": "owner",
                "role": "member",
                "purpose": "send",
                "target": {
                    "kind": "source",
                    "ref": old["source"],
                    "binding": binding["bindingRevision"],
                },
                "permissions": {"actions": ["submit"]},
                "validFrom": (now - timedelta(hours=1)).isoformat(),
                "validUntil": (now + timedelta(hours=2)).isoformat(),
            },
        },
        domain,
        token="admin",
        status=201,
    )
    return binding


def send(
    api,
    binding,
    action,
    members,
    refs=(),
    *,
    key=None,
    expected="auto",
    status=201,
    domain=A,
    **meta,
):
    return post(
        api,
        f"sources/{binding['source']}/submissions",
        {
            "purpose": "send",
            "scope": ["batch"],
            "bindingRevision": binding["bindingRevision"],
            "submissionKey": key,
            "expectedCount": len(members) if expected == "auto" else expected,
            "change": {"action": action, "generation": "first", "references": refs}
            | meta,
            "members": members,
        },
        domain,
        status=status,
    )


def allow(api, ref, x, action, **options):
    return a.permit(
        api,
        ref,
        x,
        actions=["process", "receipt"],
        read=FIELDS,
        describe=FIELDS,
        corrections=[action] if action else [],
        allowPartial=True,
        **options,
    )


def assess(db, x, ref):
    return datasets.Datasets(db, g.ctx()).assess_correction(UUID(x), UUID(ref))


def seed(api, binding, x, base, **header):
    ref = send(
        api,
        binding,
        "append",
        [row("a"), row("b")],
        [identity("k"), identity("j")],
        **header,
    )["submission"]
    allow(api, ref, x, "append")
    return ref, a.adopt(api, x, base, a.part(ref))


def test_keyed_four_actions_no_adoption(client, db):
    binding, x, base = setup(client, db)
    origin, adopted = seed(client, binding, x, base, validFrom=DATE)

    def review(action, members, refs, **args):
        ref = send(client, binding, action, members, refs, **args)["submission"]
        allow(client, ref, x, action)
        report = get(client, "submissions/" + ref, dataset=x, scope="batch")
        assert report["change"]["selection"] == adopted["selection"]
        assert "old" not in str(report)
        if action != "append":
            assert report["target"] is None
            query(client, known(ref, ("code",)), 404)
            a.adopt(
                client,
                x,
                base | {"expectedSelection": adopted["selection"]},
                a.part(ref),
                status=409,
            )
        return assess(db, x, ref)

    append = review("append", [row("a"), row("c")], [identity("k", 2), identity("m")])
    assert [d.effect for d in append.differences] == [
        "pending",
        "add",
        "retain",
        "retain",
    ]
    patch = review(
        "patch",
        [
            [{"path": ["meta", "label"], "value": None}],
            [{"path": ["items"], "value": []}],
        ],
        [identity("k", 3, 1), identity("j", 2)],
    )
    edit, missing, retained = patch.differences
    assert (edit.effect, edit.prior, edit.incoming) == ("modify", 0, 0)
    assert edit.merged == row("a") | {"meta": {"label": None, "unit": "u"}}
    assert missing.reason == "missing_predecessor" and retained.prior == 1
    assert storage.locate(patch.base, 0)[0].submission == UUID(origin)
    removed = review("remove", [{}], [identity("k", 4, 1)])
    assert [d.effect for d in removed.differences] == ["exit", "retain"]
    snapshot = review(
        "replace", [row("b2")], [identity("j", 5)], complete=True, validFrom=DATE
    )
    assert [(d.effect, d.prior) for d in snapshot.differences] == [
        ("modify", 1),
        ("exit", 0),
    ]
    empty = review("replace", [], [], complete=True, validFrom=DATE)
    assert [d.effect for d in empty.differences] == ["exit", "exit"]
    repeated = review(
        "replace", [row("a")], [identity("k")], complete=True, validFrom=DATE
    )
    assert [d.effect for d in repeated.differences] == ["retain", "exit"]
    unknown = review("replace", [], [], complete=True, validFrom=DATE, expected=None)
    assert "incomplete_replacement" in unknown.pending
    assert all(d.effect != "exit" for d in unknown.differences)
    with db.transaction() as tx:
        assert storage.current_selections(tx, UUID(x))[""][:2] == (
            UUID(adopted["selection"]),
            UUID(adopted["content"]),
        )
        assert tx.execute("SELECT count(*) FROM storage.revision").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)


def test_intent_and_source_disputes(client, db):
    binding, x, base = setup(client, db)
    ref = identity("key")
    first = send(client, binding, "append", [row("a")], [ref], key="trusted")
    g.grant(
        client,
        "submission",
        first["submission"],
        {"actions": ["receipt"]},
        token="owner",
        purpose="send",
    )
    same = send(client, binding, "append", [row("a")], [ref], key="trusted", status=200)
    assert same == first
    for action, extra in (
        ("replace", {}),
        ("append", {"scopeKey": "new"}),
        ("append", {"generation": "2"}),
        ("append", {"validFrom": DATE}),
        ("append", {"baseContent": first["submission"]}),
    ):
        assert (
            send(
                client,
                binding,
                action,
                [row("a")],
                [ref],
                key="trusted",
                status=409,
                **extra,
            )["reason"]
            == "submission_conflict"
        )
    second = send(client, binding, "append", [row("a")], [ref])
    assert first["submission"] != second["submission"]
    allow(client, first["submission"], x, "append")
    assert not get(client, "submissions/" + first["submission"], scope="batch")[
        "change"
    ]["pending"]
    send(client, binding, "append", [row("changed")], [ref])
    assert get(client, "submissions/" + first["submission"], scope="batch")["change"][
        "pending"
    ] == {"revision_conflict": [0]}
    assert (
        assess(db, x, first["submission"]).differences[0].reason == "revision_conflict"
    )
    a.adopt(client, x, base, a.part(first["submission"]), status=409)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM ingestion.source_revision"
        ).fetchone() == (1,)
        assert tx.execute(
            "SELECT count(*) FROM ingestion.revision_occurrence"
        ).fetchone() == (3,)


def test_generation_and_permission(client, db):
    binding, x, base = setup(client, db, POLICY | {"intentScope": "generation"})
    first = send(client, binding, "append", [row("a")], [identity("k")], key="same")[
        "submission"
    ]
    allow(client, first, x, "append")
    a.adopt(client, x, base, a.part(first))
    other = send(
        client,
        binding,
        "append",
        [row("a")],
        [identity("k")],
        key="same",
        generation="new",
    )["submission"]
    assert other != first
    allow(client, other, x, "append")
    assert assess(db, x, other).differences[0].effect == "add"
    missing = send(
        client, binding, "remove", [{}], [identity("k", 2, 1)], generation="new"
    )["submission"]
    allow(client, missing, x, "remove")
    assert assess(db, x, missing).differences[0].reason == "missing_predecessor"
    no_right = send(client, binding, "remove", [{}], [identity("k", 2, 1)])[
        "submission"
    ]
    allow(client, no_right, x, "patch")
    get(client, "submissions/" + no_right, dataset=x, scope="batch", status=403)
    restricted = send(
        client,
        binding,
        "replace",
        [row("n")],
        [identity("new")],
        complete=True,
        validFrom=DATE,
    )["submission"]
    allow(client, restricted, x, "replace", positions=[0])
    get(client, "submissions/" + restricted, dataset=x, scope="batch", status=403)


def test_patch_operators_and_snapshot_key(client, db):
    binding, x, base = setup(client, db, descriptor=DESC | {"key": [["code"]]})
    seed(client, binding, x, base)
    cases = [
        ([{"path": ["meta", "label"], "remove": True}], "patch"),
        ([{"path": ["meta", "label"], "value": None}], "patch"),
        ([{"path": ["meta"], "remove": True}], "required"),
        (
            [
                {"path": ["meta"], "value": {"unit": "u"}},
                {"path": ["meta", "label"], "value": "z"},
            ],
            "overlapping_edits",
        ),
        ([{"path": ["items", "0"], "value": 1}], "field_not_writable"),
        ([{"path": ["items"], "value": [99]}], "patch"),
        ([{"path": ["code"], "value": "b"}], "duplicate_key"),
        ([{"path": ["code"], "value": None}], "null"),
        ([{"path": ["meta"], "value": {}}], "required"),
        ([{"path": ["meta", "label"]}], "invalid_edit"),
        ([{"path": ["meta", "label"], "remove": 1}], "invalid_edit"),
    ]
    for rev, (ops, expected) in enumerate(cases, 2):
        ref = send(client, binding, "patch", [ops], [identity("k", rev, 1)])[
            "submission"
        ]
        allow(client, ref, x, "patch")
        diff = assess(db, x, ref).differences[0]
        assert diff.reason == expected
        if rev == 2:
            assert diff.merged["meta"] == {"unit": "u"}
        if rev == 3:
            assert diff.merged["meta"] == {"label": None, "unit": "u"}
        if rev == 7:
            assert diff.merged["items"] == [99]


def test_occurrence_identity_and_scope(client, db):
    binding, x, base = setup(client, db, POLICY | {"identity": "occurrence"})
    old = send(client, binding, "append", [row("same"), row("same")])["submission"]
    allow(client, old, x, "append")
    outcome = a.adopt(client, x, base, a.part(old, positions=[1, 0]))
    assert [d.reason for d in assess(db, x, old).differences[:2]] == [
        "existing_occurrence"
    ] * 2
    ref = send(
        client,
        binding,
        "remove",
        [{}],
        [{"position": 0}],
        baseContent=outcome["content"],
    )["submission"]
    allow(client, ref, x, "remove")
    diff = assess(db, x, ref)
    assert [(d.effect, d.prior) for d in diff.differences] == [
        ("exit", 0),
        ("retain", 1),
    ]
    assert storage.locate(diff.base, 0)[1] == 1
    for args, reason in (
        ({}, "missing_predecessor"),
        ({"baseContent": x}, "base_conflict"),
    ):
        ref = send(client, binding, "remove", [{}], [{"position": 1}], **args)[
            "submission"
        ]
        allow(client, ref, x, "remove")
        assert assess(db, x, ref).differences[0].reason == reason
    send(client, binding, "remove", [{}], [], status=422)
    send(client, binding, "append", [row("bad")], [identity("k")], status=422)


def test_atomic_contrast_and_time(client, db):
    binding, x, base = setup(client, db, POLICY | {"atomic": True})
    first = send(
        client, binding, "append", [row("a"), row("b")], [identity("k"), identity("j")]
    )["submission"]
    allow(client, first, x, "append")
    a.adopt(client, x, base, a.part(first, positions=[0]), status=409)
    a.adopt(client, x, base, a.part(first))
    ref = send(
        client, binding, "remove", [{}, {}], [identity("k", 3, 1), identity("j", 3, 2)]
    )["submission"]
    allow(client, ref, x, "remove")
    result = assess(db, x, ref)
    assert result.pending == ("group_unresolved",)
    assert all(d.effect in {"retain", "pending"} for d in result.differences)
    send(
        client, binding, "replace", [], [], validFrom=DATE, validUntil=DATE, status=422
    )


def test_source_and_partition_boundary(client, db):
    binding, _, candidate = setup(client, db)
    x, base = a.create(
        client, candidate["modelRevision"], "parts", partitions=["left", "right"]
    )
    second = register(client, {"revision": binding["contractRevision"]}, key="second")
    g.grant(
        client,
        "source",
        second["source"],
        {"actions": ["submit"]},
        token="owner",
        purpose="send",
    )
    parts = []
    for n, source in enumerate((binding, second)):
        first = send(
            client, source, "append", [row("a")], [identity("same")], scopeKey="left"
        )["submission"]
        allow(client, first, x, "append")
        parts.append(a.part(first, n))
    a.adopt(client, x, base | {"scopeKey": "left"}, *parts)
    for scope, effects in (("left", ["exit", "retain"]), ("right", [])):
        empty = send(
            client,
            binding,
            "replace",
            [],
            complete=True,
            validFrom=DATE,
            scopeKey=scope,
        )["submission"]
        allow(client, empty, x, "replace")
        outcome = assess(db, x, empty)
        assert [d.effect for d in outcome.differences] == effects
        if effects:
            assert outcome.differences[0].prior == 0


def test_patch_scope_and_workbench(db):
    with a.running_server(db.settings, a.service_app) as api:
        binding, x, base = setup(api, db)
        seed(api, binding, x, base)
        for key, path, val in (("j", ["code"], "z"), ("k", ["meta", "label"], None)):
            ref = send(
                api,
                binding,
                "patch",
                [[{"path": path, "value": val}]],
                [identity(key, "9223372036854775807", 1)],
            )["submission"]
            a.permit(
                api,
                ref,
                x,
                actions=["process", "receipt"],
                corrections=["patch"],
                read=[["meta", "label"]],
                describe=[["meta", "label"]],
            )
            get(
                api,
                "submissions/" + ref,
                scope="batch",
                dataset=x,
                status=403 if key == "j" else 200,
            )
        run = subprocess.run(
            [
                "node",
                str(Path(__file__).parents[1] / "workbench/tests/corrections.cjs"),
            ],
            input=json.dumps(
                {"base": str(api.base_url).rstrip("/"), "x": x, "ref": ref}
            ),
            check=False,
            capture_output=True,
            timeout=60,
            text=True,
            encoding="utf8",
        )
        assert run.returncode == 0, run.stderr
        authorize(api)
        stop(api, x, {"path": ["meta", "label"]}, "dataset")
        get(api, "submissions/" + ref, scope="batch", dataset=x, status=404)
