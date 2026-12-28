"""虚拟规则登记、发布和实际取数须各有独立的决定。"""

from . import test_adoption as adoption
from . import test_supply as supply
from . import test_virtual as virtual
from .test_calculation_browser import browser
from .test_calculations import post
from .test_materializations import later
from .test_service import get

base_db = virtual.base_db
db = virtual.db
client = virtual.client


def test_virtual_release_workbench(client, db):
    _, model, request, target, _, _ = virtual.start(client, db, publish=True)
    dataset = target["dataset"]
    target = adoption.change(
        client,
        dataset,
        target,
        {"quality": {"stage": "publication", "expected": 2, "purpose": "use"}},
    )
    supply.consumer(client, dataset, model)
    data = browser(
        db.settings,
        script="virtual",
        ref=request["inputs"][0]["target"]["ref"],
        revision=request["revision"],
        dataset=dataset,
        requirement=target["requirement"],
    )
    version, selection = data["virtual"], data["selected"]
    assert version["dataset"] == dataset
    assert version["requirement"] == target["requirement"]
    assert selection["manifest"]["items"][0]["content"] == version["content"]
    assert selection["manifest"]["items"][0]["virtual"] is True
    assert selection["evidence"][0]["judgment"] is None
    served = data["served"]
    assert served["outputs"][0]["result"] == [{"out1": "u"}, {"out1": "z"}]
    proof = get(client, "deliveries/" + served["deliveryRef"], token="owner")
    assert proof["supplySelection"] == selection["selection"]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM storage.representation WHERE content_id=%s",
            (version["content"],),
        ).fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (1,)
        scope = tx.execute(
            """SELECT input_scope->'evaluation' FROM service.delivery_input
               WHERE delivery_id=%s AND content_id IS NOT NULL""",
            (served["deliveryRef"],),
        ).fetchone()[0]
        assert scope["quality"][0]["verdict"] == "passed"


def test_adopt_stored_result_workbench(client, db):
    _, model, request, target, _, _ = virtual.start(client, db)
    request["outputs"] = [{"key": "port", "mode": "reference", "expiresAt": later()}]
    creation = post(client, "evaluations", {"evaluation": request})
    result = creation["outputs"][0]["resultRef"]
    data = browser(
        db.settings,
        script="adopt",
        ref=result,
        dataset=target["dataset"],
        requirement=target["requirement"],
        model=model,
    )
    assert data["adoption"]["memberCount"] == 2
    assert get(client, "results/" + result)["state"] == "closed"
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM computation.production_input WHERE result_id=%s",
            (result,),
        ).fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (0,)


def test_mixed_delivery_workbench(client, db):
    _, _, request, target, _, _ = virtual.start(client, db)
    data = browser(
        db.settings,
        script="mixed",
        ref=request["inputs"][0]["target"]["ref"],
        expires=later(),
        **target,
    )
    delivered, retained, adopted = data["joint"]["outputs"]
    assert delivered["rows"] == [{"v": "u"}, {"v": "z"}]
    assert "rows" not in retained and "rows" not in adopted
    assert retained["resultRef"] and adopted["selection"] and adopted["content"]
    proof = get(client, "deliveries/" + data["joint"]["deliveryRef"])
    assert proof["providedMembers"] == 2
    (used,) = data["reused"]["outputs"]
    assert used["reused"] and used["rows"] == delivered["rows"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (2,)
        assert tx.execute(
            "SELECT result_id::text, submission_id FROM service.delivery_input WHERE delivery_id=%s",
            (data["reused"]["deliveryRef"],),
        ).fetchall() == [(retained["resultRef"], None)]


def test_read_adoption_after_client_interruption_workbench(client, db):
    _, _, request, target, _, _ = virtual.start(client, db)
    data = browser(
        db.settings,
        script="resolve",
        ref=request["inputs"][0]["target"]["ref"],
        revision=request["revision"],
        **target,
    )
    receipt = data["observed"]
    assert receipt["requestRef"] == data["requestRef"]
    assert receipt["output"] == "port" and receipt["revision"] == request["revision"]
    assert "members" not in receipt and "rows" not in receipt
    assert receipt["selection"] == data["original"]["selection"]
    assert receipt["decision"] == data["original"]["decision"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (0,)
