"""窗口、全局记录和单值按实际端解码，不共用形态和成员数。"""

from . import test_components as components
from . import test_retrieval as retrieval
from .test_calculation_browser import browser
from .test_service import get

db = retrieval.db
client = retrieval.client


def test_component_average_workbench(client, db):
    ref = components.totals(client)
    data = browser(db.settings, script="components", ref=ref)
    output = data["answer"]["outputs"][0]
    assert output["rows"] == [{"mean": "25.00"}] and output["shape"] == "record"
    assert output["descriptor"]["fields"]["mean"]["value"]["unit"] == "u"
    assert output["evidence"]["groups"][0]["measures"]["mean"]["denominator"] == "40"
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT result_id::text FROM service.delivery_input"
        ).fetchall() == [(ref,)]


def test_window_and_global_metrics_workbench(client, db):
    money = {
        "value": {
            "type": "decimal",
            "unit": "m",
            "dimension": "length",
            "precision": 23,
            "scale": 2,
            "additive": True,
        }
    }
    fields = {"id": retrieval.INT, "amount": money}
    binding = retrieval.source(client, fields, ["evaluate"], key=[["id"]])
    rows = [
        {"id": n, "amount": f"{9007199254740992 + i}.00"}
        for n, i in enumerate([0, -1, 1, 0])
    ]
    paths = [[name] for name in fields]
    item, _ = retrieval.load(
        client,
        binding,
        rows,
        retrieval.access(paths) | {"expression": paths, "count": True},
    )
    data = browser(db.settings, script="metrics", ref=item["target"]["ref"])
    outputs = data["inline"]["outputs"]
    assert [o["shape"] for o in outputs] == ["collection", "record", "scalar"]
    assert [o["members"] for o in outputs] == [3, 1, 1]
    assert outputs[0]["rows"] == [
        {"rank": str(rank), "value1": rows[i]["amount"]}
        for rank, i in ((1, 2), (2, 0), (2, 3))
    ]
    assert outputs[0]["evidence"]["partitions"][0]["ties"] == 1
    assert outputs[1]["rows"] == [{"mean": "9007199254740992.00", "n": "4"}]
    assert outputs[1]["evidence"]["groups"][0]["measures"]["mean"]["valid"] == 4
    assert outputs[2]["rows"] == [{"out": "0.0100"}]
    receipt = get(client, "deliveries/" + data["inline"]["deliveryRef"])
    assert receipt["providedMembers"] == 5
