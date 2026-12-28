"""07.3 真实位置、共享、退出与凭证。"""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from psycopg.conninfo import conninfo_to_dict

from suliu import queries, storage
from suliu.database import Database
from suliu.recovery import reconcile_restored

from . import test_adoption as a
from . import test_governance as g
from . import test_lineage as l
from . import test_managed as m
from . import test_releases as r
from . import test_representation as rep
from . import test_supply as s
from .test_service import known, query

base_db = g.db
db = m.db
client = g.client


def officer(api):
    g.grant(
        api,
        "domain",
        None,
        {
            "actions": [
                "trace",
                "withdraw",
                "dispose_representation",
                "verify_disposition",
            ]
        },
        token="owner",
        purpose="govern",
    )


def copies(api, order, **options):
    return l.inventory(api, order, view="copies", **options)


def locate(api, ref, kind="submission"):
    return l.trace(api, ref, kind, granularity="copies")


def dispose(api, ref, action, order=None, status=201, token="owner"):
    return l.post(
        api,
        f"representations/{ref}/disposals",
        {
            "instruction": {
                "action": action,
                "basis": "approved",
                "withdrawalRef": order["withdrawalRef"] if order else None,
            }
        },
        status=status,
        token=token,
    )


def verify(api, order, proof, status=201, token="owner"):
    return l.post(
        api,
        f"withdrawals/{order['withdrawalRef']}/verifications",
        {"proof": proof},
        status=status,
        token=token,
    )


def test_source_local_and_external(client, db):
    sub = l.setup(client)
    officer(client)
    delivery = query(client, known(sub, ("name",)))["deliveryRef"]
    order = l.stop(client, sub, {"position": 0})
    page = copies(client, order)
    assert page["matched"] == 1 and not page["unresolved"]
    row = page["items"][0]
    assert row["positions"] == row["present"] == [0]
    ref = row["representation"]
    dispose(client, ref, "release", status=409)
    dispose(client, ref, "isolate", order, 404, "viewer")
    dispose(client, ref, "erase", order, 409)
    first = dispose(client, ref, "isolate", order)
    info = copies(client, order)["items"][0]
    assert info["isolated"] == [0]
    assert not verify(
        client, order, {"kind": "local", "holder": "A", "receipt": first["receipt"]}
    )["verified"]
    erased = dispose(client, ref, "erase", order)
    proof = {"kind": "local", "holder": "A", "receipt": erased["receipt"]}
    verify(client, order, proof | {"holder": "B"}, 404)
    assert verify(client, order, proof)["verified"]
    info = copies(client, order)["items"][0]
    assert not info["present"] and info["receipts"][-1]["verification"]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT position FROM storage.member WHERE representation_id=%s ORDER BY position",
            (ref,),
        ).fetchall() == [(1,), (2,)]
    assert l.inventory(client, order)["pendingExternal"] == 1
    proof = {
        "kind": "external",
        "holder": "user",
        "delivery": delivery,
        "outcome": "erased",
        "evidence": "verified-material",
        "observedAt": datetime.now(UTC).isoformat(),
    }
    verify(client, order, proof | {"holder": "other"}, 404)
    verify(client, order, proof | {"outcome": "notified"}, 422)
    assert not verify(
        client, order, proof | {"outcome": "partial", "outstanding": "copy 2"}
    )["verified"]
    assert l.inventory(client, order)["pendingExternal"] == 1
    verified = verify(
        client, order, proof | {"observedAt": datetime.now(UTC).isoformat()}
    )
    verify(
        client,
        order,
        proof | {"outcome": "partial", "outstanding": "stale material"},
        409,
    )
    page = l.inventory(client, order)
    assert page["pendingExternal"] == 0 and page["provided"] == 1
    assert page["items"][0]["verification"] == verified["decision"]
    query(client, known(sub, ("name",)), 403)


def test_reordered_and_shared_candidates(client, db):
    _, y, sub, _, adopted, _, _ = m.setup(
        client, db, copy_until=rep.future().isoformat()
    )
    officer(client)
    content = UUID(adopted["content"])
    decision = UUID(adopted["decision"])
    with db.transaction() as tx:
        staged = storage.relocate_submission(tx, UUID(sub), decision, order=(2, 0, 1))
        storage.activate_representation(tx, staged)
        source = rep.assemble(tx, content)
        candidate = storage.prepare_copy(
            tx, source, content, {0, 2, 3}, decision, rep.future(), order=(3, 0, 2)
        )
    old = next(
        r["representation"]
        for r in locate(client, sub)["items"]
        if not r["selected"] and r["submission"] == sub
    )
    moved = next(
        r for r in locate(client, sub)["items"] if r["representation"] == str(staged.id)
    )
    assert str(candidate.id) in moved["shared"]
    dispose(client, old, "release")
    dispose(client, staged.id, "release", status=409)
    order = l.stop(client, sub, {"position": 0})
    affected = {r["representation"]: r for r in copies(client, order)["items"]}
    assert affected[str(staged.id)]["positions"] == [1] and affected[str(candidate.id)][
        "positions"
    ] == [1]
    assert affected[str(staged.id)]["shared"] == []
    dispose(client, staged.id, "isolate", order)
    dispose(client, staged.id, "erase", order)
    dispose(client, candidate.id, "isolate", order)
    with db.transaction() as tx, pytest.raises(storage.ReadError):
        storage.activate_representation(tx, candidate)
    assert query(client, m.request(client, y), token="viewer")["result"] == [
        {"out": "b"}
    ]


def test_retention_and_shared_owner(client, db):
    _, y, sub, _, adopted, _, _ = m.setup(
        client, db, copy_until=rep.future(40).isoformat()
    )
    officer(client)
    content = UUID(adopted["content"])
    decision = UUID(adopted["decision"])
    with db.transaction() as tx:
        source = rep.assemble(tx, content)
        copied = storage.prepare_copy(
            tx, source, content, {0, 2, 3}, decision, rep.future()
        )
        storage.activate_representation(tx, copied)
        old = storage.physical_locations(tx, source)[0][1][0]
        next_copy = storage.relocate_submission(
            tx, UUID(sub), decision, order=(2, 1, 0)
        )
        storage.activate_representation(tx, next_copy)
    # 原载体已经不是所选提交表示，但另一个版本仍借用它的第二行。
    entry = next(
        i for i in locate(client, sub)["items"] if i["representation"] == str(old)
    )
    assert not entry["selected"] and str(copied.id) in entry["shared"]
    dispose(client, old, "release", status=409)
    order = l.stop(client, content, {"position": 1}, "content")
    borrowed = copies(client, order)["items"]
    assert len(borrowed) == 1 and borrowed[0]["representation"] == str(old)
    assert "restricted_scope" in borrowed[0]["holds"]
    dispose(client, old, "isolate", order, 409)
    assert query(client, m.request(client, y), token="viewer")["result"] == [
        {"out": "b"}
    ]
    with db.transaction() as tx:
        fixed = rep.assemble(tx, content)
        replacement = storage.prepare_copy(
            tx, fixed, content, set(range(4)), decision, rep.future()
        )
        storage.activate_representation(tx, replacement)
    dispose(client, copied.id, "release")
    assert dispose(client, old, "release")["positions"] == [0, 1, 2]
    assert query(client, m.request(client, y), token="viewer")["result"] == [
        {"out": "b"}
    ]


def test_pin_survives_stop_and_forced_isolation(client, db):
    binding, model = a.setup(client, db)
    x, base = a.create(
        client,
        model,
        rules={"independent": True, "retainUntil": "2080-01-01T00:00:00Z"},
    )
    s.permit(client, x)
    first = r.adopt(client, binding, x, base, copyUntil="2099-01-01T00:00:00Z")
    l.authorize(client)
    officer(client)
    content = first["content"]
    layout = locate(client, content, "content")["items"][0]["representation"]
    doc = r.prepare(
        client,
        x,
        content,
        supply=s.WINDOW,
        representation=layout,
        retainUntil="2090-01-01T00:00:00Z",
    )["manifest"]["release"]
    assert locate(client, content, "content")["items"][0]["candidates"] == [doc]
    selected = r.choose(client, doc)
    assert locate(client, content, "content")["items"][0]["activeSupplies"] == [doc]
    from .test_supply_stop import stop

    stop(client, doc, selected["selection"])
    order = l.stop(client, content, kind="content")
    row = copies(client, order)["items"][0]
    assert (
        not row["activeSupplies"]
        and row["retainUntil"].startswith("2080")
        and row["supplyUntil"].startswith("2090")
    )
    dispose(client, layout, "isolate", order)
    dispose(client, layout, "erase", order, 409)
    dispose(client, layout, "release", status=409)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM storage.member WHERE representation_id=%s AND isolated_by IS NOT NULL",
            (layout,),
        ).fetchone() == (2,)


@pytest.mark.parametrize("confirm", [False, True])
def test_unconfirmed_at_physical_exit(client, db, monkeypatch, confirm):
    sub = l.setup(client)
    officer(client)
    observed = []
    original = queries.observe

    def in_flight(database, delivery, interruption, sent):
        order = l.stop(admin, sub)
        row = copies(admin, order)["items"][0]
        assert row["pendingHandoffs"] == [str(delivery)]
        ref = row["representation"]
        dispose(admin, ref, "isolate", order)
        dispose(admin, ref, "erase", order, 409)
        observed.append(order)
        if confirm:
            original(database, delivery, interruption, sent)

    with (
        g.TestClient(s.service_app(db.settings)) as admin,
        monkeypatch.context() as patch,
    ):
        patch.setattr(queries, "observe", in_flight)
        reply = query(client, known(sub, ("name",)))
    order = observed[0]
    page = l.inventory(client, order)
    assert (page["pendingTransmission"], page["pendingExternal"]) == (
        int(not confirm),
        int(confirm),
    )
    row = copies(client, order)["items"][0]
    dispose(client, row["representation"], "erase", order, 201 if confirm else 409)
    if not confirm:
        verify(
            client,
            order,
            {
                "kind": "external",
                "delivery": reply["deliveryRef"],
                "holder": "user",
                "evidence": "unproven",
                "outcome": "erased",
                "observedAt": datetime.now(UTC).isoformat(),
            },
            409,
        )


def test_narrow_bans_and_wrong_scope_cannot_erase(client, db):
    sub = l.setup(client)
    officer(client)
    for scope in (
        {"subject": "user"},
        {"purpose": "use"},
        {"path": ["name"]},
        {"position": 999},
    ):
        order = l.stop(client, sub, scope)
        row = copies(client, order)["items"][0]
        assert "restricted_scope" in row["holds"]
        dispose(client, row["representation"], "isolate", order, 409)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.disposal").fetchone() == (0,)


def test_restore_offline_before_ban(db, copy_database):
    with g.TestClient(s.service_app(db.settings)) as api:
        sub = l.setup(api)
        officer(api)
        read = known(sub, ("name",))
        rights = {
            "describe": g.NAME,
            "project": g.NAME,
            "read": g.NAME,
            "disclose": g.NAME,
            "recipient": "viewer",
        }
        grant = g.grant(api, "submission", str(sub), rights, token="viewer")["grant"]
        assert len(query(api, read, token="viewer")["result"]) == 3
    original = conninfo_to_dict(db.settings.database_url.get_secret_value())["dbname"]
    with copy_database(db) as restored:
        with g.TestClient(s.service_app(db.settings)) as api:
            order = l.stop(api, sub, {"position": 0})
            g.change(api, grant, rights | {"positions": [1]})
            carrier = copies(api, order)["items"][0]["representation"]
            dispose(api, carrier, "isolate", order)
            receipt = dispose(api, carrier, "erase", order)
            verify(
                api,
                order,
                {"kind": "local", "receipt": receipt["receipt"], "holder": "A"},
            )
        through = datetime.now(UTC)
        with restored.transaction() as tx:
            assert tx.execute("SELECT count(*) FROM storage.member").fetchone() == (3,)
        assert (
            reconcile_restored(restored, None, through).pending == "missing_authority"
        )
        assert (
            reconcile_restored(
                restored,
                Database(restored.settings),
                through,
                authority_ref="different-label",
            ).pending
            == "same_database"
        )
        assert reconcile_restored(restored, db, rep.future()).pending
        status = reconcile_restored(restored, db, through)
        assert (
            status.pending is None
            and status.authority == original
            and status.cutoff >= through
        )
        with g.TestClient(s.service_app(restored.settings)) as api:
            query(api, read, 403)
            assert query(api, read, token="viewer")["result"] == [{"c0": "second"}]
            item = copies(api, order)["items"][0]
            assert not item["present"] and item["receipts"][-1]["verification"]
        with g.TestClient(s.service_app(restored.settings)) as api:
            query(api, read, 403)


def test_restore_cannot_reopen_previous_binding(db, copy_database):
    with g.TestClient(s.service_app(db.settings)) as api:
        info = g.setup_source(api)
        g.grant(
            api,
            "source",
            info["source"],
            {"actions": ["rebind"]},
            token="owner",
            purpose="register",
        )
    with copy_database(db) as restored:
        with g.TestClient(s.service_app(db.settings)) as api:
            binding = g.post(
                api,
                f"sources/{info['source']}/bindings",
                {"expectedRevision": 1, "contractRevision": info["contractRevision"]},
                status=201,
            )
            assert binding["bindingRevision"] == 2
        assert (
            reconcile_restored(restored, db, datetime.now(UTC)).pending
            == "different_scope"
        )


def test_lifecycle_workbench(db):
    with m.running_server(db.settings, s.service_app) as api:
        sub = l.setup(api)
        officer(api)
        query(api, known(sub, ("name",)))
        order = l.stop(api, sub, {"position": 0})
        run = subprocess.run(
            ["node", str(Path(__file__).parents[1] / "workbench/tests/lifecycle.cjs")],
            input=json.dumps(
                {"base": str(api.base_url).rstrip("/"), "order": order["withdrawalRef"]}
            ),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf8",
            timeout=75,
        )
        assert run.returncode == 0, run.stderr
        assert copies(api, order)["items"][0]["receipts"][0]["verification"]
        assert l.inventory(api, order)["pendingExternal"] == 0


def test_borrowed_only_candidate_release(client, db):
    _, _, sub, _, adopted, _, _ = m.setup(
        client, db, copy_until=rep.future(40).isoformat()
    )
    officer(client)
    content = UUID(adopted["content"])
    with db.transaction() as tx:
        source = rep.assemble(tx, content)
        link = storage.prepare_copy(
            tx, source, content, set(), UUID(adopted["decision"]), rep.future()
        )
    item = next(
        i
        for i in locate(client, content, "content")["items"]
        if i["representation"] == str(link.id)
    )
    assert item["positions"] == [] and item["nextAction"] == "release"
    assert any(str(link.id) in i["shared"] for i in locate(client, sub)["items"])
    assert dispose(client, link.id, "release")["positions"] == []
    assert all(str(link.id) not in i["shared"] for i in locate(client, sub)["items"])
    with (
        db.transaction() as tx,
        pytest.raises(storage.ReadError, match="representation_unavailable"),
    ):
        storage.activate_representation(tx, link)
    assert all(i["present"] == i["positions"] for i in locate(client, sub)["items"])


def test_formal_handoff_survives_stop_and_new_location(client, db, monkeypatch):
    from .test_supply_stop import stop

    _, _, x, _, first, _ = s.setup(client, db)
    current = s.publish(client, x, first["content"])
    l.authorize(client)
    officer(client)
    sub = first["source"]
    old = locate(client, sub)["items"][0]["representation"]
    original = queries.observe

    def pending(database, delivery, interruption, sent):
        stop(admin, current["manifest"]["release"], current["selection"])
        with db.transaction() as tx:
            new = storage.relocate_submission(
                tx, UUID(sub), UUID(first["decision"]), order=(1, 0)
            )
            storage.activate_representation(tx, new)
        rows = {row["representation"]: row for row in locate(admin, sub)["items"]}
        assert rows[old]["pendingHandoffs"] == [str(delivery)]
        assert not rows[str(new.id)]["pendingHandoffs"]
        assert not rows[old]["activeSupplies"]
        dispose(admin, old, "release", status=409)
        original(database, delivery, interruption, sent)

    with (
        g.TestClient(s.service_app(db.settings)) as admin,
        monkeypatch.context() as patch,
    ):
        patch.setattr(queries, "observe", pending)
        result = query(client, s.request(client, x, repeat=True), token="owner")
    assert dispose(client, old, "release")["positions"] == [0, 1]
    order = l.stop(client, sub)
    history = l.inventory(client, order)
    assert history["pendingExternal"] == 1
    assert history["items"][0]["deliveryRef"] == result["deliveryRef"]
    assert verify(
        client,
        order,
        {
            "kind": "external",
            "delivery": result["deliveryRef"],
            "holder": "owner",
            "outcome": "erased",
            "evidence": "reviewed",
            "observedAt": datetime.now(UTC).isoformat(),
        },
    )["verified"]
    assert l.inventory(client, order)["pendingExternal"] == 0


def test_overlapping_orders_do_not_erase_twice(client, db):
    sub = l.setup(client)
    officer(client)
    first = l.stop(client, sub, {"position": 1})
    ref = copies(client, first)["items"][0]["representation"]
    dispose(client, ref, "isolate", first)
    erased = dispose(client, ref, "erase", first)
    full = l.stop(client, sub)
    row = copies(client, full)["items"][0]
    assert row["present"] == [0, 2] and row["positions"] == [0, 1, 2]
    assert dispose(client, ref, "isolate", full)["positions"] == [0, 2]
    assert dispose(client, ref, "erase", full)["positions"] == [0, 2]
    verify(
        client,
        full,
        {"kind": "local", "holder": "A", "receipt": erased["receipt"]},
        404,
    )
    assert copies(client, full)["items"][0]["nextAction"] is None
