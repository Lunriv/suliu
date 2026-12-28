"""保留输出采用独立表示后，换序、重启、治理和交接边界仍按原逻辑位置解释。"""

from uuid import UUID

from suliu import materializations, queries, storage

from . import test_governance as g
from . import test_lifecycle as copies
from . import test_lineage as trace
from .test_calculations import SLOT, post
from .test_materializations import later, retain
from .test_service import get, service_app

db = g.db
client = g.client


def test_nested_and_scalar_result_after_restart_and_relayout(client, db):
    submission = str(g.load_batch(client))
    g.grant(client, "domain", None, {"actions": ["evaluate", "retain"]})
    g.grant(
        client,
        "submission",
        submission,
        {
            "read": g.ALL,
            "describe": g.ALL,
            "project": g.ALL,
            "disclose": g.ALL,
            "recipient": "user",
        },
    )
    pick = {
        "key": "rows",
        "source": SLOT,
        "ports": [
            {
                "key": "data",
                "outputs": [
                    {"key": key, "expr": [key]} for key in ("name", "array", "object")
                ],
            }
        ],
    }
    constant = {"key": "terms", "ports": [{"key": "value", "expr": {"literal": False}}]}
    graph = {
        "inputs": [SLOT],
        "nodes": [pick, constant],
        "outputs": [
            {"key": "elements", "source": {"node": "rows", "port": "data"}},
            {"key": "flag", "source": {"node": "terms", "port": "value"}},
        ],
    }
    req = {
        "definition": graph,
        "inputs": [
            {"source": SLOT, "target": {"kind": "source_slice", "ref": submission}}
        ],
        "outputs": [
            {"key": k, "mode": "reference", "expiresAt": later()}
            for k in ("elements", "flag")
        ],
    }
    response = post(client, "evaluations", {"evaluation": req})
    assert "deliveryRef" not in response
    group, flag = [item["resultRef"] for item in response["outputs"]]
    with db.transaction() as tx:
        view = materializations.complete_result(tx, g.ctx(), UUID(group))
        read = view.read(tx, 10)
        prior = view.fixed.representation.id
        moved = storage.prepare_representation(
            tx,
            result=UUID(group),
            members=dict(zip(read.positions, read.members, strict=True)),
            shared={},
            decision=view.prior.ref,
            order=(2, 0, 1),
            until=view.saved.expires,
        )
        assert prior != moved.id
        storage.activate_representation(tx, moved)
    with g.TestClient(service_app(db.settings)) as restarted:
        single = post(restarted, "deliveries", {"kind": "result", "resultRef": flag})[
            "outputs"
        ][0]
        assert single["shape"] == "scalar" and single["rows"] == [{"value": False}]
        claim = post(restarted, "deliveries", {"kind": "result", "resultRef": group})
        assert claim["outputs"][0]["rows"] == [
            {
                "name": name,
                "array": [{"x": "x", "y": "y"}],
                "object": {"label": "value", "flag": "secret"},
            }
            for name in ("first", "second", "third")
        ]
        assert (
            get(restarted, "deliveries/" + claim["deliveryRef"])["providedMembers"] == 3
        )
        trace.authorize(restarted)
        order = trace.stop(restarted, group, {"position": 1}, kind="result")
        page = copies.copies(restarted, order)
        assert {p["representation"]: p["positions"] for p in page["items"]} == {
            str(prior): [1],
            str(moved.id): [2],
        }
        post(restarted, "queries", {"kind": "result", "resultRef": group}, 403)
        assert post(restarted, "queries", {"kind": "result", "resultRef": flag})[
            "outputs"
        ][0]["rows"] == [{"value": False}]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM storage.revision").fetchone() == (0,)


def test_inflight_result_obligation_survives_closure_until_receipt(
    client, db, monkeypatch
):
    ref, _, _ = retain(client)
    trace.authorize(client)
    copies.officer(client)
    observed = []
    observe = queries.observe

    def before_confirmation(database, delivery, interruption, sent):
        post(another, "results/" + ref + "/closures", {"basis": "end"})
        (item,) = copies.locate(another, ref, "result")["items"]
        assert (
            item["pendingHandoffs"] == [str(delivery)]
            and "transmission" in item["holds"]
        )
        copies.dispose(another, item["representation"], "release", status=409)
        observed.append(item["representation"])
        observe(database, delivery, interruption, sent)

    with (
        g.TestClient(service_app(db.settings)) as another,
        monkeypatch.context() as patch,
    ):
        patch.setattr(queries, "observe", before_confirmation)
        first = post(client, "deliveries", {"kind": "result", "resultRef": ref})
    assert observed and first["outputs"][0]["members"] == 2
    copies.dispose(client, observed[0], "release")
    assert get(client, "deliveries/" + first["deliveryRef"])["providedMembers"] == 2
