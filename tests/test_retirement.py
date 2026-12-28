"""03.4 真实新依赖、未迁范围与历史解释分离。"""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copyfile
from uuid import UUID

from suliu import datasets, storage
from suliu.migrate import MIGRATIONS, upgrade
from suliu.model.registry import get_revision

from . import conftest
from . import test_adoption as a
from . import test_evolution as e
from . import test_governance as g
from . import test_managed as m
from . import test_migration as migration
from .test_adoption_upgrade import copy_history
from .test_lineage import authorize, stop, trace
from .test_registry import A, contract, issue, post
from .test_service import get, query
from .test_sources import register

legacy_db = conftest.postgres
base_db = a.base_db
db = a.db
client = g.client


def permit(api, ref):
    return g.grant(
        api,
        "revision",
        ref,
        {"actions": ["retire", "describe_revision", "compare"]},
        token="viewer",
        purpose="govern",
    )["grant"]


def decide(api, rev, action="stop_adoption", status=200, **kwargs):
    return post(
        api,
        f"revisions/{rev}/retirements",
        {"action": action, "reason": "reviewed", "purpose": "govern"} | kwargs,
        token="viewer",
        status=status,
    )


def explain(api, rev, status=200):
    return get(api, f"revisions/{rev}", token="viewer", purpose="govern", status=status)


def owner(api, kind, ref, *actions):
    g.grant(api, kind, ref, {"actions": actions}, token="owner", purpose="register")


def successor(api, db, binding, model):
    previous = binding["contractRevision"]
    with db.transaction() as tx:
        definition = str(get_revision(tx, A, UUID(previous)).definition_id)
    owner(api, "definition", definition, "revise")
    draft = post(
        api,
        f"definitions/{definition}/revisions",
        contract(model, previous),
        status=201,
    )
    owner(api, "revision", draft["revision"], "issue", "bind")
    issue(api, draft, previous=previous)
    return draft["revision"]


def switch(api, binding, contract_revision):
    source = binding["source"]
    owner(api, "source", source, "rebind")
    return post(
        api,
        f"sources/{source}/bindings",
        {"expectedRevision": 1, "contractRevision": contract_revision},
        status=201,
    )


def test_actual_dependencies_migration_and_retirement(client, db):
    binding, old = a.setup(client, db)
    old_contract = binding["contractRevision"]
    new = e.revision(client, db, old, a.MODEL)
    owner(client, "revision", new, "issue", "bind")
    issue(client, {"revision": new}, previous=old)
    g.grant(client, "revision", new, {"actions": ["bind"]})
    next_contract = successor(client, db, binding, new)
    authorize(client)
    grant = permit(client, old)
    permit(client, new)
    x, base = a.create(client, old, partitions=["a", "b", "c"])
    ref = a.submit_values(client, binding, "xy")
    a.permit(client, ref, x, disclose=[["v"]], recipient="viewer")
    target = m.TARGET | {
        "processor": {"actor": "user", "subject": "user", "role": "member"}
    }
    g.grant(client, "dataset", x, target, token="viewer")
    left = base | {"scopeKey": "a"}
    right = base | {"scopeKey": "b"}
    first = a.adopt(client, x, left, a.part(ref, positions=[0]))
    other = a.adopt(client, x, right, a.part(ref, positions=[1]))
    g.grant(client, "content", first["content"], target, token="viewer")
    fixed = m.request(client, first["content"], "content")
    before = query(client, fixed, token="viewer")
    initial = explain(client, old)
    assert initial["historical"] and not initial["retirements"]
    assert decide(client, old, "retire", 409)["reason"] == "stop_required"
    stopped = decide(client, old)
    assert stopped["outcome"] == "recorded" and stopped["decision"]["effective"]
    report = stopped["impact"]
    assert (
        report["bindings"],
        report["selections"],
        report["unselected"],
        report["confirmed"],
    ) == (1, 2, 1, 1)
    assert {i["scopeKey"] for i in report["items"] if i["action"] == "migrate"} == {
        "a",
        "b",
    }
    assert a.submit_values(client, binding, "z")
    assert (
        register(client, {"revision": old_contract}, key="new", status=409)["reason"]
        == "adoption_stopped"
    )
    assert (
        a.adopt(
            client,
            x,
            left | {"expectedSelection": first["selection"]},
            a.part(ref, positions=[0]),
            status=409,
        )["reason"]
        == "adoption_stopped"
    )
    moved = migration.migrate(client, x, left, first, new)
    assert (
        a.adopt(
            client,
            x,
            left
            | {"expectedSelection": moved["selection"], "content": first["content"]},
            status=409,
        )["reason"]
        == "adoption_stopped"
    )
    blocked = decide(client, old, "retire")
    assert blocked["outcome"] == "blocked" and blocked["decision"] is None
    assert blocked["impact"]["retainedOrigins"] == 1
    assert [
        i["content"] for i in blocked["impact"]["items"] if i["action"] == "migrate"
    ] == [other["content"]]
    migration.migrate(client, x, right, other, new)
    assert decide(client, old, "retire")["impact"]["bindings"] == 1
    switch(client, binding, next_contract)
    done = decide(client, old, "retire")
    assert done["outcome"] == "recorded"
    assert done["impact"]["selections"] == done["impact"]["bindings"] == 0
    assert done["impact"]["retainedOrigins"] == 2
    info = explain(client, old)
    assert info["definition"] == initial["definition"]
    assert [d["action"] for d in info["retirements"]] == ["stop_adoption", "retire"]
    assert "reviewed" not in str(info)
    assert (
        get(client, "deliveries/" + before["deliveryRef"], token="viewer")["revision"]
        == old
    )
    assert query(client, fixed, token="viewer")["result"] == before["result"]
    assert (
        trace(client, before["deliveryRef"], "delivery")["items"][0]["modelRevision"]
        == old
    )
    assert e.collect(client, old, new, baseline="writer")[before["deliveryRef"]][
        "confirmed"
    ]
    assert (
        register(client, {"revision": old_contract}, key="new", status=409)["reason"]
        == "revision_retired"
    )
    stop(client, ref, {"path": ["v"]})
    query(client, fixed, 403, "viewer")
    g.change(client, grant, None)
    explain(client, old, 404)
    with db.transaction() as tx:
        assert len(storage.heads(tx, UUID(x))) == 2
        assert tx.execute("SELECT count(*) FROM model.retirement").fetchone() == (2,)
        assert tx.execute(
            "SELECT reason,evidence->'identity'->>'subject' FROM model.retirement WHERE action='retire'"
        ).fetchone() == ("reviewed", "viewer")


def test_scopes_and_stop_while_adopting(client, db, monkeypatch):
    binding, old = a.setup(client, db)
    x, base = a.create(client, old)
    ref = a.submit_values(client, binding, "a")
    a.permit(client, ref, x)
    permit(client, old)
    assert "retire" not in {
        v["operation"]
        for v in get(client, "capabilities", token="viewer", purpose="govern")[
            "operations"
        ]
    }
    denied = decide(client, old, status=403)
    assert "impact" not in denied and x not in str(denied)
    authorize(client)
    initial = datasets._assess_fixed

    def during(*args):
        result = initial(*args)
        assert decide(client, old, appliesTo="adoption")["outcome"] == "recorded"
        return result

    with monkeypatch.context() as patch:
        patch.setattr(datasets, "_assess_fixed", during)
        assert (
            a.adopt(client, x, base, a.part(ref), status=409)["reason"]
            == "adoption_stopped"
        )
    assert decide(client, old, "retire", 409)["reason"] == "stop_required"
    assert (
        decide(client, old, status=409, appliesTo="adoption")["reason"]
        == "retirement_conflict"
    )
    register(client, {"revision": binding["contractRevision"]}, key="second")
    assert decide(client, old, appliesTo="binding")["impact"]["bindings"] == 2
    assert (
        post(
            client,
            "datasets",
            {
                "purpose": "use",
                "namespace": "n",
                "stableKey": "later",
                "modelRevision": old,
                "requirements": {},
            },
            token="user",
            status=409,
        )["reason"]
        == "adoption_stopped"
    )
    with db.transaction() as tx:
        assert not storage.heads(tx, UUID(x))
        assert tx.execute("SELECT count(*) FROM storage.revision").fetchone() == (0,)


def test_contract_and_indirect_admission(client, db):
    binding, old = a.setup(client, db)
    authorize(client)
    contract_id = binding["contractRevision"]
    permit(client, contract_id)
    permit(client, old)
    assert (
        decide(client, contract_id, appliesTo="adoption", status=422)["reason"]
        == "invalid_retirement_scope"
    )
    assert decide(client, contract_id)["impact"]["bindings"] == 1
    assert (
        register(client, {"revision": contract_id}, key="blocked", status=409)["reason"]
        == "adoption_stopped"
    )
    x, base = a.create(client, old)
    ref = a.submit_values(client, binding, "v")
    a.permit(client, ref, x)
    a.adopt(client, x, base, a.part(ref))
    changed = successor(client, db, binding, old)
    switch(client, binding, changed)
    assert decide(client, contract_id, "retire")["outcome"] == "recorded"
    assert explain(client, contract_id)["definition"]["body"]["modelRevision"] == old
    draft = contract(old)
    draft["shortKey"] = "pending"
    pending = post(client, "definitions", draft, status=201)
    owner(client, "revision", pending["revision"], "issue")
    permit(client, pending["revision"])
    assert (
        decide(client, pending["revision"], status=409)["reason"] == "unissued_revision"
    )
    decide(client, old)
    assert issue(client, pending, status=409)["reason"] == "adoption_stopped"
    assert (
        register(client, {"revision": changed}, key="also-blocked", status=409)[
            "reason"
        ]
        == "adoption_stopped"
    )
    assert not explain(client, pending["revision"])["issued"]


def test_explicit_time_and_truncation(client, db):
    binding, old = a.setup(client, db)
    authorize(client)
    permit(client, old)
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    assert (
        decide(client, old, status=422, effectiveAt=past)["reason"]
        == "backdated_retirement"
    )
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    a.create(client, old, partitions=[str(k) for k in range(12)])
    report = decide(client, old, effectiveAt=future)
    assert not report["decision"]["effective"]
    assert report["impact"]["truncated"] and report["impact"]["unselected"] == 12
    assert len(report["impact"]["items"]) < 13
    assert decide(client, old, "retire", 409)["reason"] == "stop_required"
    register(client, {"revision": binding["contractRevision"]}, key="during-window")
    assert explain(client, old)["retirements"] == [report["decision"]]


def test_retirement_workbench(db):
    with a.running_server(db.settings, a.service_app) as api:
        _, old = a.setup(api, db)
        authorize(api)
        permit(api, old)
        new = e.revision(
            api, db, old, a.MODEL | {"fields": {"v": {"value": {"type": "boolean"}}}}
        )
        e.permit(api, new)
        run = subprocess.run(
            ["node", str(Path(__file__).parents[1] / "workbench/tests/evolution.cjs")],
            input=json.dumps(
                {
                    "base": str(api.base_url).rstrip("/"),
                    "writer": old,
                    "reader": new,
                    "retire": True,
                }
            ),
            capture_output=True,
            encoding="utf8",
            timeout=60,
            check=False,
        )
        assert run.returncode == 0, run.stderr
        assert len(explain(api, old)["retirements"]) == 1


def test_upgrade_0012_with_live_selection_and_delivery(client, db, legacy_db, tmp_path):
    x, _, _, _, first, _, _ = m.setup(client, db)
    historical = m.request(client, first["content"], "content")
    receipt = query(client, historical, token="viewer")
    revision = receipt["resolvedInputs"][0]["revision"]
    permit(client, revision)
    for path in sorted(MIGRATIONS.glob("*.sql"))[:12]:
        copyfile(path, tmp_path / path.name)
    assert len(upgrade(legacy_db, tmp_path)) == 12
    copy_history(db, legacy_db, managed=True)
    assert upgrade(legacy_db)[0] == "0013_revision_retirement.sql"
    assert not upgrade(legacy_db)
    settings = db.settings.model_copy(
        update={"database_url": type(db.settings.database_url)(legacy_db)}
    )
    with a.running_server(settings, a.service_app) as api:
        assert explain(api, revision)["retirements"] == []
        result = decide(api, revision)
        assert result["impact"]["confirmed"] == 1
        assert any(
            item["ref"] == x and item["selection"] == first["selection"]
            for item in result["impact"]["items"]
        )
        assert query(api, historical, token="viewer")["result"] == receipt["result"]
        assert (
            get(api, "deliveries/" + receipt["deliveryRef"], token="viewer")["revision"]
            == revision
        )
