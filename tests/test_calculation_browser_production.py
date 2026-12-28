"""正反查实际生产链，并用确定结果位置阻断后续读取。"""

from . import test_analytics as analysis
from . import test_analytics_production as origin
from . import test_lifecycle as lifecycle
from . import test_lineage as lineage
from .test_analytics_results import result_input
from .test_calculation_browser import browser
from .test_lineage import inventory
from .test_materializations import retain
from .test_retrieval import call
from .test_service import get

db = analysis.db
client = analysis.client


def test_production_workbench(client, db):
    source, first, last = origin.saved_chain(client)
    supplied = call(client, "deliveries", {"kind": "result", "resultRef": first})
    summary = analysis.analyze(client, result_input(last), measure="display")
    historical = origin.production(client, last, "result", backward=True)
    data = browser(
        db.settings,
        script="production",
        token="viewer",
        purpose="govern",
        source=source,
        first=first,
        last=last,
        delivery=summary["deliveryRef"],
    )
    assert data["backward"]["items"] == historical["items"]
    assert {data[page]["items"][0]["result"] for page in ["start", "tail"]} == {
        first,
        last,
    }
    order = data["order"]
    assert order["blockedScope"]["path"] == ["display"]
    assert order["blockedScope"]["position"] == 0 and not order["unresolved"]
    affected = inventory(client, order)
    assert affected["matched"] == 2
    assert {item["deliveryRef"] for item in affected["items"]} == {
        supplied["deliveryRef"],
        summary["deliveryRef"],
    }
    call(client, "deliveries", {"kind": "result", "resultRef": first}, status=403)
    analysis.analyze(client, result_input(last), measure="display", status=403)


def test_release_result_workbench(client, db):
    ref, _, _ = retain(client)
    lineage.authorize(client)
    lifecycle.officer(client)
    data = browser(db.settings, script="result-lifecycle", ref=ref, close=True)
    assert get(client, "results/" + ref)["state"] == "closed"
    (copy,) = lifecycle.locate(client, ref, "result")["items"]
    assert data["after"] == copy
    assert copy["present"] == [] and "released" in copy["holds"]
    assert copy["receipts"][0]["positions"] == [0, 1]


def test_erase_result_position_workbench(client, db):
    ref, _, _ = retain(client)
    lineage.authorize(client)
    lifecycle.officer(client)
    data = browser(db.settings, script="result-lifecycle", ref=ref, close=False)
    assert data["isolated"]["isolated"] == [1]
    (copy,) = lifecycle.copies(client, data["order"])["items"]
    assert data["after"] == copy
    assert copy["present"] == [] and copy["positions"] == [1]
    assert lifecycle.locate(client, ref, "result")["items"][0]["present"] == [0]
