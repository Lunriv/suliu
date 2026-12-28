"""同一浏览器按不同身份发现输入、保留、采用、供应、查证、追溯并撤回。"""

from . import test_lineage as lineage
from . import test_supply as supply
from . import test_virtual as virtual
from .test_calculation_browser import browser
from .test_calculations import post
from .test_materializations import later
from .test_service import get

base_db = virtual.base_db
db = virtual.db
client = virtual.client


def test_browser_calculation_to_withdrawal(client, db):
    _, model, request, target, _, _ = virtual.start(client, db, publish=True)
    dataset = target["dataset"]
    source = request["inputs"][0]["target"]["ref"]
    supply.consumer(client, dataset, model)
    lineage.authorize(client)
    data = browser(
        db.settings,
        script="journey",
        ref=source,
        expires=later(),
        model=model,
        dataset=dataset,
        requirement=target["requirement"],
    )
    result = data["saved"]["outputs"][0]["resultRef"]
    selected = data["selected"]
    assert selected["manifest"]["items"][0]["content"] == data["adopted"]["content"]
    assert not selected["manifest"]["items"][0].get("virtual")
    served = data["served"]
    assert served["outputs"][0]["result"] == [{"out1": "u"}, {"out1": "z"}]
    proof = get(client, "deliveries/" + served["deliveryRef"], token="owner")
    assert proof["supplySelection"] == selected["selection"]
    assert proof["providedMembers"] == 2 and proof["evidence"] == "L0"
    assert data["backward"]["items"][0]["deliveryRef"] == served["deliveryRef"]
    assert {
        i.get("result") or i.get("adoptedResult") for i in data["produced"]["items"]
    } == {result}
    affected = lineage.inventory(client, data["order"])
    assert data["affected"]["items"] == affected["items"]
    assert affected["matched"] == affected["pendingExternal"] == 1
    assert affected["items"][0]["deliveryRef"] == served["deliveryRef"]
    post(client, "deliveries", {"kind": "result", "resultRef": result}, 403)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (1,)
        assert tx.execute(
            "SELECT count(*) FROM computation.production_input WHERE result_id=%s",
            (result,),
        ).fetchone() == (1,)
        assert tx.execute(
            """SELECT DISTINCT original.result_id::text
                 FROM storage.representation adopted
                 JOIN storage.part part ON part.representation_id=adopted.id
                 JOIN storage.representation original ON original.id=part.carrier_id
                WHERE adopted.content_id=%s""",
            (data["adopted"]["content"],),
        ).fetchall() == [(result,)]
