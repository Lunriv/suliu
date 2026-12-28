"""已采用派生内容在重核、发布、受控供应和源许可失效时使用同一生产依据。"""

from . import test_adoption as a
from . import test_governance as g
from . import test_judgments as j
from . import test_supply as s
from .test_calculations import post
from .test_derived_adoption import permit_transform, scenario
from .test_service import get, query

base_db = a.base_db
db = a.db
client = g.client


def test_derived_supply_and_reauthorization(client, db):
    req, model, _ = scenario(client, db)
    grant = permit_transform(client, db)
    (port,) = post(client, "evaluations", {"evaluation": req})["outputs"]
    dataset = req["outputs"][0]["adopt"]["dataset"]
    s.permit(client, dataset)
    s.consumer(client, dataset, model)
    first = s.publish(client, dataset, port["content"])
    body = s.request(client, dataset, repeat=True)
    result = query(client, body, token="owner")
    assert [o["result"] for o in result["outputs"]] == [
        [{"x0": "a"}, {"x0": "b"}],
        [{"x1": "a"}, {"x1": "b"}],
    ]
    g.change(client, grant, None)
    query(client, body, token="owner", status=404)
    historical = get(client, "deliveries/" + result["deliveryRef"], token="owner")
    assert historical["supplySelection"] == first["selection"]
    assert historical["release"] == first["manifest"]["release"]


def test_reassess_derived_and_return_to_content(client, db):
    req, _, _ = scenario(
        client, db, rules={"quality": {"purpose": "use", "expected": 2}}
    )
    permit_transform(client, db)
    (port,) = post(client, "evaluations", {"evaluation": req})["outputs"]
    target = req["outputs"][0]["adopt"]
    x = target["dataset"]
    j.reviewer(client, x)
    check = j.assess(client, target | port)
    assert check["verdict"] == "passed"
    target["previous"] = port["selection"]
    (second,) = post(client, "evaluations", {"evaluation": req})["outputs"]
    with db.transaction() as tx:
        model = tx.execute(
            "SELECT model_revision FROM storage.revision WHERE id=%s",
            (port["content"],),
        ).fetchone()[0]
    restored = a.adopt(
        client,
        x,
        {
            "modelRevision": str(model),
            "expectedSelection": second["selection"],
            "requirement": target["requirement"],
            "basis": "revert",
            "content": port["content"],
        },
    )
    assert restored["content"] == port["content"]
    assert restored["selection"] not in (port["selection"], second["selection"])
    assert (
        post(client, "evaluations", {"evaluation": req}, 409)["reason"]
        == "selection_conflict"
    )
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT count(*), (array_agg(id ORDER BY number DESC))[1]::text
            FROM storage.adoption WHERE dataset_id=%s""",
            (x,),
        ).fetchone() == (3, restored["selection"])
        assert tx.execute("SELECT count(*) FROM computation.production").fetchone() == (
            2,
        )


def test_derived_asset_tracks_the_published_content_until_an_explicit_switch(
    client, db
):
    from . import test_service_targets as targets

    req, model, _ = scenario(client, db)
    permit_transform(client, db)
    (clean,) = post(client, "evaluations", {"evaluation": req})["outputs"]
    target = req["outputs"][0]["adopt"]
    dataset = target["dataset"]
    targets.grant(client, "domain", None, "register_asset")
    targets.grant(client, "dataset", dataset, "bind_asset")
    s.permit(client, dataset)
    asset = targets.call(
        client,
        "assets",
        assetKey="pair",
        composition=targets.composition(dataset, dataset),
    )["asset"]
    ports = ("one", "two")
    s.permit(client, asset, "asset")
    s.consumer(client, asset, model, "asset", ports)
    release = s.publish(client, asset, clean["content"], kind="asset", ports=ports)
    prior = s.request(client, asset, "asset")
    target["previous"] = clean["selection"]
    field = req["definition"]["nodes"][0]["ports"][0]["outputs"][0]
    field["expr"] = ["v"]
    (raw,) = post(client, "evaluations", {"evaluation": req})["outputs"]
    assert raw["content"] != clean["content"] and raw["selection"] != clean["selection"]
    pinned = query(client, prior, token="owner")
    assert [x["result"] for x in pinned["outputs"]] == [
        [{"x0": "a"}, {"x0": "b"}],
        [{"x1": "a"}, {"x1": "b"}],
    ]
    switched = s.publish(
        client, asset, raw["content"], release["selection"], kind="asset", ports=ports
    )
    latest = query(client, s.request(client, asset, "asset"), token="owner")
    assert [x["result"] for x in latest["outputs"]] == [
        [{"x0": " a "}, {"x0": " b "}],
        [{"x1": " a "}, {"x1": " b "}],
    ]
    for delivered, selection in [(pinned, release), (latest, switched)]:
        proof = get(client, "deliveries/" + delivered["deliveryRef"], token="owner")
        assert proof["supplySelection"] == selection["selection"]
        assert proof["release"] == selection["manifest"]["release"]
