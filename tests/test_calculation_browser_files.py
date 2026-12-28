"""可选独立版本桶的逐卷领取、跳卷、续读和原交付查证。"""

from copy import deepcopy

from . import test_adoption as adoption
from . import test_feedback as feedback
from . import test_files as files
from . import test_governance as grants
from . import test_releases as releases
from . import test_supply as supply
from . import test_virtual as virtual
from .test_calculation_browser import browser, result_journey
from .test_calculation_browser_operations import subscription_journey
from .test_calculations import post
from .test_service import get, known, query

base_db = files.base_db
db = files.db
file_app = files.file_app
api = files.api


def test_snapshot_with_file_exchange_workbench(api, db):
    subscription_journey(api, db)


def test_result_with_file_exchange_workbench(api, db):
    result_journey(api, db, call_revision=False)


def test_file_terms_workbench(api, db):
    sub, _ = files.upload(api, db)
    source = feedback.proof_source(api)
    with db.transaction() as tx:
        (domain,) = tx.execute(
            """SELECT id FROM governance.grant_record WHERE subject='user'
               AND closed_at IS NULL AND permissions->'actions' ? 'register_dataset'"""
        ).fetchone()
    grants.change(api, str(domain), None)
    grants.grant(api, "domain", None, {"actions": ["review_feedback"]})
    data = browser(
        db.settings,
        script="terms",
        file=True,
        ref=sub["submission"],
        terms=feedback.terms(source, "L1"),
    )
    assert data["first"] == data["last"]
    proof = get(api, "deliveries/" + data["last"])
    assert proof["file"]["missing"] == []
    assert proof["feedback"]["missing"] == ["L1"]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.feedback_contract"
        ).fetchone() == (1,)


def test_file_exchange_workbench(api, db):
    sub, _ = files.upload(api, db)
    ref = sub["submission"]
    reference = query(api, known(ref, ["v"]))
    data = browser(db.settings, script="exchange", ref=ref)
    parts = data["parts"]
    assert [part["volume"]["number"] for part in parts] == [0, 2, 1]
    assert len({part["volume"]["documentSha256"] for part in parts}) == 1
    result = [
        part["result"][0]["v"]
        for part in sorted(parts, key=lambda p: p["volume"]["number"])
    ]
    assert result == [r["c0"] for r in reference["result"]]
    delivery = get(api, "deliveries/" + parts[0]["deliveryRef"])
    assert delivery["file"]["confirmed"] == [0, 1, 2]
    assert delivery["file"]["missing"] == []
    assert delivery["providedMembers"] == len(result)
    assert data["direct"]["deliveryRef"] != delivery["deliveryRef"]
    assert data["direct"]["result"] == [{"v": v} for v in result]


def test_dynamic_supply_file_workbench(api, db):
    binding, model, request, target, _, _ = virtual.start(api, db)
    physical = deepcopy(request)
    physical["outputs"] = [{"key": "port", "mode": "adopt", "adopt": target}]
    (before,) = post(api, "evaluations", {"evaluation": physical})["outputs"]
    dataset, options = adoption.create(api, model, key="live")
    rule = {"dataset": dataset, "requirement": options["requirement"], "previous": None}
    virtual.authorize(api, db, rule, publish=True)
    request["inputs"][0]["target"] = {"kind": "dataset", "ref": target["dataset"]}
    content = virtual.choose(api, rule, request)["content"]
    grants.grant(
        api,
        "dataset",
        dataset,
        {
            "actions": ["query_supply", "verify_delivery", "export"],
            "recipient": "owner",
            "supply": [
                {
                    "scopeKey": "main",
                    "port": "dataset",
                    "revision": model,
                    "fields": files.FIELDS,
                }
            ],
        },
        token="owner",
    )
    bundle = releases.prepare(api, dataset, content, supply=supply.WINDOW, virtual=True)
    releases.choose(api, bundle["manifest"]["release"])

    def session(**options):
        return browser(
            db.settings, script="dynamic", token="owner", dataset=dataset, **options
        )

    original = session()["first"]
    assert original["outputs"][0]["result"] == [{"out1": "u"}]
    delivery = original["deliveryRef"]
    following, _ = virtual.source(api, binding, target["dataset"], ("two", "three"))
    target["previous"] = before["selection"]
    physical["inputs"][0]["target"]["ref"] = following
    post(api, "evaluations", {"evaluation": physical})
    data = session(delivery=delivery)
    assert data["resumed"]["outputs"][0]["result"] == [{"out1": "z"}]
    assert data["resumed"]["deliveryRef"] == delivery
    assert (
        data["resumed"]["volume"]["documentSha256"]
        == original["volume"]["documentSha256"]
    )
    assert data["first"]["outputs"][0]["result"] == [{"out1": "two"}]
    assert data["first"]["deliveryRef"] != delivery
    assert get(api, "deliveries/" + delivery, token="owner")["providedMembers"] == 2
