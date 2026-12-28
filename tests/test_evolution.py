"""03.2 由已签模型或契约定位真实消费，历史固定、反查只读。"""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from suliu.model.registry import get_revision

from . import test_adoption as a
from . import test_corrections as c
from . import test_governance as g
from . import test_lineage as lineage
from . import test_managed as m
from .test_lineage import authorize
from .test_registry import A, contract, draft, issue, post
from .test_service import known, query
from .test_sources import submit

base_db = a.base_db
db = a.db
client = g.client


def compare(
    api,
    writer,
    reader,
    *,
    baseline="reader",
    operations=None,
    status=200,
    token="viewer",
    purpose="govern",
    **scope,
):
    payload = {
        "purpose": purpose,
        "readerRevision": reader,
        "operations": operations or [{"action": "read"}],
        "detailed": True,
    }
    if baseline:
        payload["impact"] = {"baseline": baseline} | scope
    return post(
        api, f"revisions/{writer}/comparisons", payload, token=token, status=status
    )


def revision(api, db, old, descriptor):
    with db.transaction() as tx:
        target = get_revision(tx, A, UUID(old))
    g.grant(
        api,
        "definition",
        str(target.definition_id),
        {"actions": ["revise"]},
        token="owner",
        purpose="register",
    )
    return post(
        api,
        f"definitions/{target.definition_id}/revisions",
        draft(descriptor, old),
        status=201,
    )["revision"]


def permit(api, *refs):
    for ref in refs:
        g.grant(
            api,
            "revision",
            ref,
            {"actions": ["compare"]},
            token="viewer",
            purpose="govern",
        )


def collect(api, writer, reader, **kwargs):
    rows = []
    after = None
    while True:
        result = compare(api, writer, reader, after=after, **kwargs)
        assert result["external"] == "unknown"
        rows.extend(result["items"])
        after = result["nextAfter"]
        if not result["truncated"]:
            assert after is None
            break
        assert after
    assert len(rows) == len({(r["kind"], r["ref"], r["binding"]) for r in rows})
    return {r["ref"]: r for r in rows}


def test_hidden_contribution_and_declared_target(client, db):
    x, y, s, t, active, _, source = m.setup(client, db)
    with db.transaction() as tx:
        old = str(
            tx.execute(
                "SELECT model_revision FROM storage.dataset WHERE id=%s", (x,)
            ).fetchone()[0]
        )
    unused, _ = a.create(
        client,
        old,
        "never-read",
        rules={"quality": {"purpose": "use", "predicate": m.QUALIFIER}},
    )
    d1 = query(client, m.request(client, x), token="viewer")["deliveryRef"]
    d2 = query(client, m.request(client, y), token="viewer")["deliveryRef"]
    candidate = revision(
        client,
        db,
        old,
        a.MODEL
        | {"fields": a.MODEL["fields"] | {"gate": {"value": {"type": "boolean"}}}},
    )
    permit(client, old, candidate)
    page = compare(client, candidate, old, limit=1, operations=[{"path": ["v"]}])
    assert page["declared"][0]["status"] == "satisfied"
    assert page["truncated"] and len(page["items"]) == 1
    rows = collect(client, candidate, old, limit=3, operations=[{"path": ["v"]}])
    assert rows[d1]["status"] == "affected" and rows[d1]["confirmed"]
    assert [v["path"] for v in rows[d1]["differences"]] == [["gate"]]
    assert rows[d2]["status"] == "excluded"
    assert rows[unused]["status"] == "affected"
    assert {"action": "equality", "path": ["gate"]} in rows[unused]["operations"]
    assert rows[active["content"]]["selection"] == active["selection"]
    assert rows[active["content"]]["via"] == [x]
    assert rows[source["source"]]["current"]
    assert rows[t]["binding"] == 1 and rows[s]["kind"] == "submission"
    assert "open" not in str(rows)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT issued_at FROM model.revision WHERE id=%s", (candidate,)
        ).fetchone() == (None,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (2,)


def test_direction_visibility_and_empty_dependencies(client, db):
    def schema(maximum):
        return a.MODEL | {
            "fields": {
                "v": {"value": {"type": "integer", "minimum": "0", "maximum": maximum}}
            }
        }

    _, old = a.setup(client, db, schema("9"))
    new = revision(client, db, old, schema("99"))
    x, _ = a.create(client, old)
    g.grant(client, "revision", new, {"actions": ["compare"]})
    plain = compare(client, new, old, baseline=None, token="user", purpose="use")
    assert plain[0]["status"] == "conflict"
    denied = compare(client, new, old, token="user", purpose="use", status=404)
    assert x not in str(denied) and "items" not in denied and "truncated" not in denied
    authorize(client)
    permit(client, old, new)
    assert collect(client, new, old)[x]["status"] == "affected"
    assert collect(client, old, new, baseline="writer")[x]["status"] == "excluded"
    assert compare(client, old, new, status=409)["reason"] == "unissued_revision"


def test_changes_use_bound_policy_and_real_paths(client, db):
    binding, x, base = c.setup(client, db)
    _, adopted = c.seed(client, binding, x, base)
    old = binding["contractRevision"]
    model = base["modelRevision"]
    with db.transaction() as tx:
        target = get_revision(tx, A, UUID(old))
    body = contract(model, old)
    body["draft"]["body"]["changes"] = c.POLICY | {"writable": [["meta", "label"]]}
    new = post(
        client, f"definitions/{target.definition_id}/revisions", body, status=201
    )["revision"]
    authorize(client)
    permit(client, old, new, model)
    for i, (path, value) in enumerate([(["code"], "c"), (["meta", "label"], None)]):
        ref = c.send(
            client,
            binding,
            "patch",
            [[{"path": path, "value": value}]],
            [c.identity("k", i + 2, 1)],
        )["submission"]
        c.allow(client, ref, x, "patch")
        assert c.assess(db, x, ref).differences[0].effect == "modify"
        if i == 0:
            blocked = ref
    pending = c.send(client, binding, "remove", [{}], [c.identity("k", 4)])[
        "submission"
    ]
    ops = [{"action": "read"}, {"action": "patch"}]
    page = compare(client, old, new, operations=ops, baseline="writer")
    assert [r["status"] for r in page["declared"]] == ["satisfied", "conflict"]
    rows = collect(client, old, new, baseline="writer")
    assert rows[pending]["status"] == "unknown"
    assert rows[pending]["differences"][0]["reason"] == "missing_predecessor"
    assert rows[blocked]["differences"][0]["reason"] == "field_not_writable"
    assert rows[ref]["status"] == "excluded"
    assert rows[binding["source"]]["status"] == "affected"
    assert rows[adopted["content"]]["status"] == "excluded"
    assert x not in rows
    assert (
        compare(client, model, model, operations=[{"action": "remove"}])["declared"][0][
            "status"
        ]
        == "unknown"
    )


def test_direct_delivery_and_unconfirmed_use(client, db):
    ref = lineage.setup(client)
    plain = known(ref, ("name",))
    first = query(client, plain)["deliveryRef"]
    filtered = query(client, plain | {"filter": lineage.FILTER, "distinct": True})[
        "deliveryRef"
    ]
    with db.transaction() as tx:
        old = str(
            tx.execute(
                "SELECT model_revision FROM service.delivery_input WHERE delivery_id=%s",
                (first,),
            ).fetchone()[0]
        )
        descriptor = get_revision(tx, A, UUID(old)).draft.body.descriptor.model_dump(
            mode="json"
        )
    descriptor["fields"]["flag"] = {"value": {"type": "boolean"}}
    new = revision(client, db, old, descriptor)
    permit(client, old, new)
    rows = collect(client, new, old)
    assert rows[first]["status"] == "excluded"
    assert rows[filtered]["via"] == [str(ref)]
    assert rows[filtered]["status"] == "affected"
    assert [v["path"] for v in rows[filtered]["differences"]] == [["flag"]]
    assert not any(
        json.dumps(value) in json.dumps(rows) for value in ("keep", "yes", "secret")
    )
    with db.transaction() as tx:
        tx.execute(
            "ALTER TABLE service.delivery ADD CONSTRAINT no_confirm CHECK(false) NOT VALID"
        )
    with a.running_server(db.settings, a.service_app) as api:
        pending = query(api, plain)["deliveryRef"]
    report = collect(client, new, old)[pending]
    assert report["status"] == "unknown" and not report["confirmed"]


def test_impact_workbench(db):
    with a.running_server(db.settings, a.service_app) as api:
        _, _, _, _, result, _, _ = m.setup(api, db)
        with db.transaction() as tx:
            old = str(
                tx.execute(
                    "SELECT model_revision FROM storage.revision WHERE id=%s",
                    (result["content"],),
                ).fetchone()[0]
            )
        new = revision(api, db, old, a.MODEL)
        permit(api, old, new)
        run = subprocess.run(
            ["node", str(Path(__file__).parents[1] / "workbench/tests/evolution.cjs")],
            input=json.dumps(
                {"base": str(api.base_url).rstrip("/"), "writer": new, "reader": old}
            ),
            check=False,
            capture_output=True,
            timeout=60,
            text=True,
            encoding="utf8",
        )
        assert run.returncode == 0, run.stderr


def test_rebinding_actual_writer_and_historical_content(client, db):
    def numeric(upper):
        return a.MODEL | {
            "fields": {
                "v": {"value": {"type": "integer", "minimum": "0", "maximum": upper}}
            }
        }

    first, narrow = a.setup(client, db, numeric("9"))
    s = submit(client, first, [{"v": 3}], count=1)["submission"]
    wide = revision(client, db, narrow, numeric("99"))

    def manage(kind, ref, *actions):
        g.grant(
            client, kind, ref, {"actions": actions}, token="owner", purpose="register"
        )

    manage("revision", wide, "issue", "bind")
    issue(client, {"revision": wide}, previous=narrow)
    previous = first["contractRevision"]
    with db.transaction() as tx:
        definition = str(get_revision(tx, A, UUID(previous)).definition_id)
    manage("definition", definition, "revise")
    next_binding = post(
        client,
        f"definitions/{definition}/revisions",
        contract(wide, previous),
        status=201,
    )
    manage("revision", next_binding["revision"], "issue", "bind")
    issue(client, next_binding, previous=previous)
    source = first["source"]
    manage("source", source, "rebind")
    second = post(
        client,
        f"sources/{source}/bindings",
        {"expectedRevision": 1, "contractRevision": next_binding["revision"]},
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
                "target": {"kind": "source", "ref": source, "binding": 2},
                "permissions": {"actions": ["submit"]},
                "validFrom": (now - timedelta(hours=1)).isoformat(),
                "validUntil": (now + timedelta(hours=1)).isoformat(),
            },
        },
        token="admin",
        status=201,
    )
    t = submit(client, second, [{"v": 3}], count=1)["submission"]
    g.grant(client, "revision", wide, {"actions": ["bind"]})
    x, base = a.create(client, wide)
    for ref in (s, t):
        a.permit(client, ref, x, disclose=m.VALUE, recipient="viewer")
    mixed = a.adopt(client, x, base, a.part(s), a.part(t, 1))
    g.grant(
        client,
        "dataset",
        x,
        m.TARGET
        | {"processor": {"subject": "user", "actor": "user", "role": "member"}},
        token="viewer",
    )
    sent = query(client, m.request(client, x), token="viewer")["deliveryRef"]
    selected = a.adopt(
        client, x, base | {"expectedSelection": mixed["selection"]}, a.part(t)
    )
    authorize(client)
    permit(client, narrow, wide)
    earlier = collect(client, wide, narrow)
    assert earlier[source]["binding"] == 1 and not earlier[source]["current"]
    assert earlier[s]["status"] == "affected" and t not in earlier
    assert earlier[mixed["content"]]["status"] == "excluded"
    assert not earlier[mixed["content"]]["current"]
    assert earlier[sent]["status"] == "excluded"
    assert earlier[sent]["comparedModels"] == [wide]
    assert selected["content"] not in earlier
    later = collect(client, wide, narrow, baseline="writer")
    assert later[source]["binding"] == 2 and later[source]["current"]
    assert later[selected["content"]]["selection"] == selected["selection"]
    assert later[mixed["content"]]["status"] == "affected"
    assert set(later[mixed["content"]]["comparedModels"]) == {wide, narrow}
    assert later[t]["differences"][0]["reason"] == "integer_range"
