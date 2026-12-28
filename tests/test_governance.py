"""真实 U01/U02/U03 串联。只替换企业身份源和初始有权登记依据。"""

from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from suliu.access import approve_disclosure, describe
from suliu.api import create_app
from suliu.context import RequestContext
from suliu.database import Database
from suliu.governance.policy import ACTIONS, Target, Use
from suliu.governance.records import (
    Denied,
    authorized_transaction,
    decide_use,
    record_restriction,
)
from suliu.migrate import upgrade
from suliu.model.validation import Predicate
from suliu.sources import Sources, SourceTarget

from .permissions import A, B, authority, grant, identify, post
from .test_postgres import db_settings
from .test_registry import FLAT, contract, draft, issue
from .test_sources import receipt, register, submit


@pytest.fixture
def db(settings, postgres):
    upgrade(postgres)
    return Database(
        db_settings(
            settings,
            postgres,
            max_request_bytes=24000,
            max_response_bytes=8192,
            statement_timeout_ms=2000,
        )
    )


@pytest.fixture
def client(db):
    with TestClient(
        create_app(db.settings, authenticate=identify, grant_authority=authority)
    ) as api:
        yield api


def ctx(token="user", domain=A, purpose="use"):
    return RequestContext(identify(token), uuid4().hex, domain.key, purpose, ("batch",))


def change(client, ref, permissions, status=200, by="admin"):
    return post(
        client,
        f"grants/{ref}/changes",
        {"purpose": "manage", "expectedRevision": ref, "permissions": permissions},
        A,
        token=by,
        status=status,
    )


def setup_source(client, domain=A, descriptor=None):
    def manage(kind, ref, *actions):
        grant(
            client,
            kind,
            ref,
            {"actions": actions},
            domain,
            token="owner",
            purpose="register",
        )

    grant(
        client,
        "domain",
        None,
        {"actions": ["register", "register_source"], "trustedKeys": True},
        domain,
        token="owner",
        purpose="register",
    )
    leaf = {"value": {"type": "text"}}
    descriptor = descriptor or {
        "grain": "item",
        "ordered": True,
        "fields": {
            "name": leaf,
            "flag": leaf,
            "internal": leaf,
            "object": {
                "value": {"type": "object", "fields": {"label": leaf, "flag": leaf}}
            },
            "array": {
                "value": {
                    "type": "array",
                    "items": {"type": "object", "fields": {"x": leaf, "y": leaf}},
                }
            },
        },
    }
    model = post(client, "definitions", draft(descriptor), domain, status=201)
    manage("revision", model["revision"], "issue", "bind")
    issue(client, model, domain)
    source_spec = post(
        client, "definitions", contract(model["revision"]), domain, status=201
    )
    manage("revision", source_spec["revision"], "issue", "bind")
    issue(client, source_spec, domain)
    binding = register(client, source_spec, domain)
    grant(
        client,
        "source",
        binding["source"],
        {"actions": ["submit"]},
        domain,
        token="owner",
        purpose="send",
    )
    return binding


def load_batch(client, domain=A):
    source = setup_source(client, domain)
    rows = [
        {
            "name": name,
            "flag": flag,
            "internal": hidden,
            "object": {"label": "value", "flag": "secret"},
            "array": [{"x": "x", "y": "y"}],
        }
        for name, flag, hidden in [
            ("first", "no", "keep"),
            ("second", "yes", "keep"),
            ("third", "yes", "hide"),
        ]
    ]
    result = submit(client, source, rows, domain, count=3)
    return UUID(result["submission"])


NAME = [["name"]]
ALL = [
    ["name"],
    ["flag"],
    ["internal"],
    ["object", "label"],
    ["object", "flag"],
    ["array", "x"],
    ["array", "y"],
]
LIMITED = {
    "describe": [["name"], ["flag"], ["object", "label"], ["array", "x"]],
    "read": [["name"], ["flag"], ["internal"], ["object", "label"], ["array", "x"]],
    "project": [["name"], ["object", "label"], ["array", "x"]],
    "filters": [
        {"path": ["flag"], "value": "yes"},
        {"path": ["flag"], "value": "none"},
    ],
    "internal": [{"path": ["internal"], "value": "keep"}],
    "disclose": NAME,
    "recipient": "destination",
}
BASIC = {"read": NAME, "project": NAME}


def read(db, ref, context=None, paths=(("name",),), predicate=None):
    return Sources(db, context or ctx()).read(
        SourceTarget(ref), paths, predicate=predicate
    )


def test_management_contract_exposes_exact_target_actions(client, db):
    schema = client.get("/openapi.json").json()
    actions = schema["components"]["schemas"]["Permissions"]["properties"]["actions"]
    assert actions["x-actions-by-target"] == {
        kind: sorted(names) for kind, names in ACTIONS.items()
    }
    assert actions["items"]["enum"] == sorted(set.union(*ACTIONS.values()))
    assert set(actions["x-actions-by-target"]) == set(
        schema["components"]["schemas"]["Target"]["properties"]["kind"]["enum"]
    )
    public = create_app(db.settings).openapi()
    assert "/api/v1/grants" not in public["paths"]
    assert "Permissions" not in public["components"]["schemas"]


def test_authority_and_real_chain(client, db):
    denied = grant(
        client, "domain", None, {"actions": ["register"]}, token="admin", status=403
    )
    assert denied["reason"] == "forbidden"
    grant(client, "domain", None, {"actions": ["register"]}, by="owner", status=403)
    ref = load_batch(client)
    target = {"submission": str(ref)}
    receipt(client, target, status=404)
    receipt(client, {"submission": str(uuid4())}, status=404)
    grant(client, "submission", str(ref), {"actions": ["receipt"]}, token="owner")
    assert receipt(client, target)["target"] is None
    with pytest.raises(Denied):
        read(db, ref, ctx("owner"))
    grant(client, "submission", str(ref), BASIC)
    result = read(db, ref)
    assert result.positions == (0, 1, 2)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT result FROM governance.audit WHERE id=%s", (result.decision_ref,)
        ).fetchone() == ("allowed",)
        assert (
            tx.execute(
                "SELECT count(*) FROM governance.audit WHERE result='denied'"
            ).fetchone()[0]
            >= 4
        )
        assert (
            tx.execute("""SELECT count(*) FROM model.revision r JOIN governance.audit a
                      ON (r.issuance->>'basis')::uuid=a.id WHERE a.action='issue'""").fetchone()
            == (2,)
        )
        assert (
            tx.execute("""SELECT count(*) FROM ingestion.submission s JOIN governance.audit a
                      ON (s.acceptance->>'basis')::uuid=a.id WHERE a.action='submit'""").fetchone()
            == (1,)
        )


def test_fields_predicates_and_output_dependencies(client, db):
    ref = load_batch(client)
    grant(client, "submission", str(ref), LIMITED)
    user = ctx()
    assert {x.path for x in describe(db, user, ref)} == {
        tuple(p) for p in LIMITED["describe"]
    }
    approved = Predicate(path=("flag",), value="yes")
    result = read(db, ref, predicate=approved)
    assert result.members == [{"name": "second"}] and result.positions == (1,)
    assert (
        read(db, ref, predicate=Predicate(path=("flag",), value="none")).members == []
    )
    for path in ("flag", "internal", "object", "array", "alias"):
        with pytest.raises(Denied):
            read(db, ref, paths=((path,),))
    for path, value in [("flag", "other"), ("internal", "keep")]:
        with pytest.raises(Denied):
            read(db, ref, predicate=Predicate(path=(path,), value=value))
    with authorized_transaction(db, user) as tx:
        disclose = approve_disclosure(
            tx,
            user,
            result,
            recipient="destination",
            fields=(("name",),),
            expressions=(),
            predicate=approved,
        )
    for recipient, fields, expressions in [
        ("another", (("name",),), ()),
        ("destination", (("flag",),), ()),
        ("destination", (), (("flag",),)),
    ]:
        with pytest.raises(Denied), authorized_transaction(db, user) as tx:
            approve_disclosure(
                tx,
                user,
                result,
                recipient=recipient,
                fields=fields,
                expressions=expressions,
                predicate=approved,
            )
    with (
        pytest.raises(Denied, match="input_not_proven"),
        authorized_transaction(db, user) as tx,
    ):
        approve_disclosure(
            tx,
            user,
            result,
            recipient="destination",
            fields=(("name",),),
            expressions=(),
            predicate=Predicate(path=("flag",), value="none"),
        )
    with db.transaction() as tx:
        details = tx.execute(
            "SELECT details FROM governance.audit WHERE id=%s", (disclose.ref,)
        ).fetchone()[0]
        assert details["dependencies"] == [["flag"], ["internal"], ["name"]]
        assert tx.execute(
            "SELECT count(*) FROM governance.audit WHERE result='empty'"
        ).fetchone() == (1,)
        assert "secret" not in str(
            tx.execute("SELECT details FROM governance.audit").fetchall()
        )
    grant(client, "submission", str(ref), {"read": ALL, "project": ALL}, token="viewer")
    full = read(db, ref, ctx("viewer"), (("object",), ("array",)))
    assert full.members[0] == {
        "object": {"label": "value", "flag": "secret"},
        "array": [{"x": "x", "y": "y"}],
    }


def test_context_and_independent_actions(client, db):
    a, b = load_batch(client), load_batch(client, B)
    target = Target(kind="submission", ref=a)
    grant(client, "submission", str(a), BASIC)
    user = ctx()
    first = read(db, a, user)
    with pytest.raises(Denied, match="no_grant"):
        read(db, b, ctx(domain=B))
    grant(client, "submission", str(b), BASIC, B)
    assert read(db, b, ctx(domain=B)).members == first.members
    with (
        pytest.raises(Denied, match="combination_not_granted"),
        authorized_transaction(db, user) as tx,
    ):
        decide_use(
            tx,
            user,
            Use("combine", target, other_target=Target(kind="submission", ref=b)),
        )
    with pytest.raises(Denied), authorized_transaction(db, user) as tx:
        decide_use(tx, user, Use("list", target))
    for other in [ctx("viewer"), ctx("wrong_role"), ctx("agent"), ctx(purpose="other")]:
        with pytest.raises(Denied, match="no_grant"):
            read(db, a, other)
    receipt(client, {"submission": str(a)}, token="other_org", status=404)
    grant(client, "submission", str(a), BASIC, token="agent")
    assert read(db, a, ctx("agent")).members == first.members
    for token in ("different", "other_actor"):
        with pytest.raises(Denied):
            read(db, a, ctx(token))
    grant(
        client,
        "submission",
        str(a),
        {"actions": ["list"], "describe": NAME},
        token="viewer",
    )
    viewer = ctx("viewer")
    with authorized_transaction(db, viewer) as tx:
        assert decide_use(tx, viewer, Use("list", target)).grant_id
    assert [f.path for f in describe(db, viewer, a)] == [("name",)]
    with pytest.raises(Denied):
        read(db, a, viewer)
    receipt(client, {"submission": str(a)}, token="viewer", status=403)
    grant(client, "submission", str(a), BASIC, token="owner", expired=True)
    with pytest.raises(Denied, match="outside_term"):
        read(db, a, ctx("owner"))


def authorize_output(db, result, *, expr=False):
    user = ctx()
    with authorized_transaction(db, user) as tx:
        return approve_disclosure(
            tx,
            user,
            result,
            recipient="destination",
            fields=() if expr else (("name",),),
            expressions=(("name",),) if expr else (),
        )


def test_changes_recheck_input_and_retire_old_refs(client, db):
    a = load_batch(client)
    grant(client, "submission", str(a), {"read": [["object"]]}, status=422)
    grant(client, "submission", str(a), {"read": [["other"]]}, status=422)
    grant(client, "submission", str(a), LIMITED | {"project": ALL}, status=422)
    p = LIMITED | {"expression": NAME}
    old = grant(client, "submission", str(a), p)["grant"]
    grant(client, "submission", str(a), p, status=409)
    first = read(db, a)
    assert first.positions == (0, 1)
    assert authorize_output(db, first, expr=True)
    change(client, old, None, by="viewer", status=404)
    change(client, str(uuid4()), None, by="viewer", status=404)
    change(client, old, p | {"internal": []}, status=422)
    changed = change(client, old, p | {"positions": [0], "maxMembers": 1})
    assert changed["previous"] == old
    change(client, old, None, status=409)
    with pytest.raises(Denied):
        authorize_output(db, first)
    current = read(db, a)
    assert current.positions == (0,)
    assert authorize_output(db, current)
    reduced = change(client, changed["grant"], {"describe": NAME})
    with pytest.raises(Denied):
        authorize_output(db, current)
    with pytest.raises(Denied):
        read(db, a)
    assert describe(db, ctx(), a)
    assert change(client, reduced["grant"], None)["closed"]
    with pytest.raises(Denied):
        describe(db, ctx(), a)


def test_prohibition_beats_new_grant_and_preserves_other_scopes(client, db):
    a = load_batch(client)
    old = grant(client, "submission", str(a), LIMITED)["grant"]
    grant(client, "submission", str(a), BASIC, token="viewer")
    result = read(db, a)
    assert authorize_output(db, result)
    with db.transaction() as tx:
        block = record_restriction(
            tx,
            ctx("admin", purpose="manage"),
            a,
            basis="order",
            subject="user",
            purpose="use",
            path=("name",),
        )
    assert ("name",) not in {x.path for x in describe(db, ctx(), a)}
    assert read(db, a, paths=(("object", "label"),)).members
    assert read(db, a, ctx("viewer")).members
    with pytest.raises(Denied, match="restricted"):
        authorize_output(db, result)
    change(client, old, None)
    grant(client, "submission", str(a), LIMITED)
    with pytest.raises(Denied, match="restricted"):
        read(db, a)
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT count(*) FROM governance.audit
            WHERE restriction_id=%s AND result='denied'""",
            (block,),
        ).fetchone() == (2,)


def test_rejected_dependency_rolls_back_only_business_work(client, db):
    grant(
        client,
        "domain",
        None,
        {"actions": ["register"]},
        token="owner",
        purpose="register",
    )
    model = post(client, "definitions", draft(FLAT), status=201)
    denied = post(client, "definitions", contract(model["revision"]), status=404)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM model.definition").fetchone() == (1,)
        assert tx.execute(
            """SELECT action,result FROM governance.audit
            WHERE request_ref=%s""",
            (denied["requestRef"],),
        ).fetchall() == [("bind", "denied")]
    grant(
        client,
        "revision",
        model["revision"],
        {"actions": ["issue"]},
        token="owner",
        purpose="register",
    )
    issue(client, model)
    grant(
        client,
        "definition",
        model["definition"],
        {"actions": ["revise"]},
        token="owner",
        purpose="register",
    )
    new = post(
        client,
        f"definitions/{model['definition']}/revisions",
        draft(FLAT, model["revision"]),
        status=201,
    )
    issue(client, new, previous=model["revision"], status=404)


def test_receipt_and_replay_do_not_inherit_submit_or_read(client, db):
    source = setup_source(client)
    submit(client, source, [], count=0, token="viewer", status=404)
    row = {
        "name": "one",
        "flag": False,
        "internal": 123,
        "object": {"label": "ok", "flag": "yes"},
        "array": [],
        "unregistered": "unknown",
    }
    batch = submit(client, source, [row], key="trusted", count=1)
    submit(client, source, [row], key="trusted", count=1, status=404)
    grant(
        client,
        "submission",
        batch["submission"],
        {"actions": ["receipt"], "describe": [["flag"]]},
        token="owner",
        purpose="send",
    )
    assert submit(client, source, [row], key="trusted", count=1, status=200) == batch
    checked = receipt(client, batch, purpose="send")
    assert checked["target"] is None and checked["unknown"] == []
    assert [issue["path"] for issue in checked["conflicts"]] == [["flag"]]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM ingestion.submission").fetchone() == (
            1,
        )


def test_receipt_respects_original_binding_restrictions(client, db):
    source = setup_source(client, descriptor=FLAT)
    item = submit(client, source, [], count=0)
    grant(
        client,
        "submission",
        item["submission"],
        {"actions": ["receipt"], "read": [["id"]]},
        token="owner",
    )
    assert receipt(client, item)["target"]["ref"] == item["submission"]
    with db.transaction() as tx:
        record_restriction(
            tx,
            ctx("admin", purpose="manage"),
            None,
            basis="order",
            source=UUID(source["source"]),
            binding=source["bindingRevision"],
            action="read",
            path=("id",),
        )
    current = receipt(client, item)
    assert current["validCount"] == 0 and current["target"] is None


def test_predicate_types_are_distinct():
    from suliu.governance.policy import Permissions, permits

    one = Predicate(path=("f",), value=1)
    yes = Predicate(path=("f",), value=True)
    p = Permissions(read=[["f"]], describe=[["f"]], filters=[one])
    target = Target(kind="submission", ref=uuid4())
    assert permits(p, Use("filter", target, predicate=one))
    assert not permits(p, Use("filter", target, predicate=yes))
    assert not p.model_copy(update={"filters": (yes,)}).narrows(p)
