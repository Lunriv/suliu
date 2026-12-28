"""加工交付按角色、序号和端口反查。只打开对应范围，不回显内容和条件值。"""

from uuid import uuid4

from suliu.handoffs import prepare_evidence

from . import test_analytics as analysis
from . import test_governance as governance
from .permissions import grant
from .test_lineage import authorize, inventory, stop, trace
from .test_retrieval import access

db = analysis.db
client = analysis.client


def test_mixed_evidence_trace_does_not_collapse_the_first_input(client):
    binding = analysis.numeric_source(client)
    first, _ = analysis.batch(client, binding, 1, ["8.5421", "9.5410"])
    check, _ = analysis.batch(client, binding, 3, ["8.7123", "9.5215"])
    claim = analysis.reserve_claim(client, first, check)
    result = analysis.assess(client, claim, check)
    authorize(client)
    page = trace(client, result["deliveryRef"], "delivery")
    assert page["matched"] == page["provided"] == 1
    assert page["inputs"] == page["contributions"] == 2
    report = page["items"][0]
    assert report["query"]["processing"] == "assessment"
    assert report["query"]["assessmentRef"] == result["assessmentRef"]
    assert report["submission"] is None and "grant" not in report
    assert [entry["ordinal"] for entry in report["processingInputs"]] == [0, 1]
    assert [entry["submission"] for entry in report["processingInputs"]] == [
        first["target"]["ref"],
        check["target"]["ref"],
    ]
    assert len({entry["readDecision"] for entry in report["processingInputs"]}) == 2
    assert all(entry["positions"] == [0, 1] for entry in report["processingInputs"])
    assert [out["key"] for out in report["processedOutputs"]] == ["assessment"]
    assert "8.5421" not in str(page) and "9.5215" not in str(page)
    narrow = trace(
        client, check["target"]["ref"], scope={"path": ["x"]}, granularity="query"
    )
    assert narrow["inputs"] == 1 and len(narrow["items"]) == 1
    scoped = narrow["items"][0]
    assert first["target"]["ref"] not in str(scoped)
    (entry,) = scoped["processingInputs"]
    assert "positions" not in entry
    assert entry["dependencies"] == [
        {
            "path": ["x"],
            "reasons": [{"operation": "processing", "output": "assessment"}],
        }
    ]
    order = stop(client, check["target"]["ref"], {"path": ["x"], "position": 1})
    affected = inventory(client, order)
    assert affected["matched"] == affected["pendingExternal"] == 1
    assert affected["items"][0]["deliveryRef"] == result["deliveryRef"]
    assert trace(client, result["deliveryRef"], "delivery")["items"] == [report]


def test_processed_filter_only_records_operation_and_grant_position(client):
    binding = analysis.numeric_source(client)
    predicate = {"path": ["x"], "op": "gt", "value": "7.23456"}
    item, _ = analysis.batch(
        client,
        binding,
        1,
        [2, 9],
        permissions=access([["id"], ["x"]]) | {"filters": [predicate]},
    )
    authorize(client)
    result = analysis.analyze(client, item, filter=predicate)
    (report,) = trace(client, result["deliveryRef"], "delivery")["items"]
    assert "7.23456" not in str(report)
    (entry,) = report["processingInputs"]
    assert entry["predicateIndex"] == 0
    assert {"operation": "filter", "op": "gt"} in entry["dependencies"][0]["reasons"]


def test_constant_handoff_has_no_fabricated_input_or_delivery(client, db):
    authorize(client)
    grant(client, "domain", None, {"actions": ["analyze"]})
    ref = uuid4()
    with db.transaction() as tx:
        prepare_evidence(
            tx,
            governance.ctx(),
            ref,
            (),
            kind="calculation",
            evidence={
                "actions": ["analyze"],
                "members": 1,
                "coverage": "complete",
                "truncated": False,
            },
        )
    page = trace(client, ref, "delivery")
    assert page["matched"] == page["unconfirmed"] == 1
    assert page["inputs"] == page["contributions"] == page["provided"] == 0
    (item,) = page["items"]
    assert item["processingInputs"] == [] and "grant" not in item
    assert item["processedOutputs"][0]["key"] == "calculation"
    assert item["authorizedMembers"] == 1 and item["providedMembers"] is None
    assert item["subject"] == "user" and item["submission"] is None
    trace(client, ref, "delivery", status=403, ctx={"domain": "B", "purpose": "govern"})
