"""独立产物可被多目标采用，一次生产与多次受控使用必须分开。"""

import pytest

from suliu.computation import engine

from . import test_adoption as a
from . import test_governance as g
from . import test_lifecycle as lifecycle
from . import test_lineage as lineage
from . import test_releases as releases
from . import test_supply as supply
from .test_calculations import post
from .test_derived_adoption import viewer
from .test_managed import request
from .test_materializations import later
from .test_service import get, query
from .test_virtual import start

base_db = a.base_db
db = a.db
client = g.client


@pytest.mark.parametrize("closed", [False, True])
def test_one_result_adopted_by_two_independent_targets(client, db, monkeypatch, closed):
    _, model, req, target, grant, _ = start(client, db)
    req["outputs"] = [{"key": "port", "mode": "reference", "expiresAt": later()}]
    ref = post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]

    def no_execution(*args, **kwargs):
        raise AssertionError("adoption should use the retained result")

    monkeypatch.setattr(engine, "execute", no_execution)
    info = get(client, "capabilities", resultRef=ref)
    assert (
        next(
            o["bindings"][0]["operationId"]
            for o in info["operations"]
            if o["operation"] == "adopt"
        )
        == "adoptDataset"
    )
    y, opts = a.create(client, model, key="another")
    viewer(client, "dataset", y)
    first = {
        "requirement": target["requirement"],
        "expectedSelection": None,
        "basis": "verified",
        "modelRevision": model,
        "resultRef": ref,
    }
    x = target["dataset"]
    one = a.adopt(client, x, first)
    two = a.adopt(client, y, opts | {"resultRef": ref})
    assert one["content"] != two["content"] and one["selection"] != two["selection"]
    assert one["memberCount"] == two["memberCount"] == 2
    a.adopt(client, x, first, status=409)
    specs = [request(client, key) for key in (x, y)]
    for spec in specs:
        assert query(client, spec, token="viewer")["result"] == [
            {"out": "u"},
            {"out": "z"},
        ]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM computation.production_input WHERE result_id=%s",
            (ref,),
        ).fetchone() == (2,)
        assert tx.execute(
            "SELECT count(*) FROM computation.production WHERE result_id=%s", (ref,)
        ).fetchone() == (1,)
        assert tx.execute(
            """SELECT count(*) FROM storage.part p JOIN storage.representation r
           ON r.id=p.carrier_id WHERE r.result_id=%s""",
            (ref,),
        ).fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM storage.source_part").fetchone() == (0,)
    lineage.authorize(client)
    lifecycle.officer(client)
    if closed:
        post(client, "results/" + ref + "/closures", {"basis": "done"})
        post(client, "deliveries", {"kind": "result", "resultRef": ref}, 409)
    for spec in specs:
        assert query(client, spec, token="viewer")["result"] == [
            {"out": "u"},
            {"out": "z"},
        ]
    (carrier,) = lifecycle.locate(client, ref, "result")["items"]
    assert carrier["result"] == ref and "shared" in carrier["holds"]
    assert set(carrier["contents"]) == {one["content"], two["content"]}
    lifecycle.dispose(client, carrier["representation"], "release", status=409)
    g.change(client, grant, None)
    for spec in specs:
        query(client, spec, token="viewer", status=404)
    get(client, "capabilities", resultRef=ref, status=409 if closed else 404)


def test_publication_of_shared_result_respects_retention_without_forcing_copy(
    client, db
):
    _, model, req, target, _, _ = start(client, db, publish=True)
    x = target["dataset"]
    supply.consumer(client, x, model)
    req["outputs"] = [{"key": "port", "mode": "reference", "expiresAt": later()}]
    ref = post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]
    adopted = a.adopt(
        client,
        x,
        {
            "requirement": target["requirement"],
            "expectedSelection": None,
            "basis": "verified",
            "modelRevision": model,
            "resultRef": ref,
        },
    )
    content = adopted["content"]
    releases.prepare(
        client,
        x,
        content,
        supply=supply.WINDOW,
        retainUntil="2090-01-01T00:00:00Z",
        status=409,
    )
    supply.publish(client, x, content)
    spec = supply.request(client, x)
    post(client, "results/" + ref + "/closures", {"basis": "done"})
    assert query(client, spec, token="owner")["outputs"][0]["result"] == [
        {"x0": "u"},
        {"x0": "z"},
    ]
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT count(*) FROM storage.part p JOIN storage.representation r
           ON r.id=p.carrier_id WHERE r.result_id=%s""",
            (ref,),
        ).fetchone() == (1,)


def test_direct_reuse_adoption_links_to_real_result_and_stops_on_its_withdrawal(
    client, db, monkeypatch
):
    from suliu import evaluations

    _, _, req, target, _, _ = start(client, db)
    req["outputs"] = [{"key": "port", "mode": "reference", "expiresAt": later()}]
    saved = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    ref = saved["resultRef"]
    original = evaluations.prepare
    opened = []

    def bind_once(*args, **kwargs):
        opened.append(kwargs.get("replay", False))
        return original(*args, **kwargs)

    req["outputs"] = [{"key": "port", "mode": "adopt", "adopt": target, "reuse": ref}]
    with monkeypatch.context() as patch:
        patch.setattr(evaluations, "prepare", bind_once)
        adopted = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    assert adopted["reused"] and opened == [False]
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT p.evidence->>'adoptedResult',i.result_id::text
           FROM computation.production p JOIN computation.production_input i ON i.production_id=p.ref
           WHERE p.content_id=%s""",
            (adopted["content"],),
        ).fetchone() == (ref, ref)
    spec = request(client, target["dataset"])
    assert query(client, spec, token="viewer")["result"] == [{"out": "u"}, {"out": "z"}]
    lineage.authorize(client)
    lineage.stop(client, ref, kind="result")
    query(client, spec, token="viewer", status=403)
    post(
        client,
        "evaluations",
        {"evaluation": req | {"outputs": [{"key": "port", "reuse": ref}]}},
        403,
    )
    fresh = post(
        client, "evaluations", {"evaluation": req | {"outputs": [{"key": "port"}]}}
    )
    assert fresh["outputs"][0]["rows"] == [{"v": "u"}, {"v": "z"}]
