"""更正材料先核实再采用，关联维护需另行更新，不附带领取正文。"""

from datetime import UTC, datetime

from . import test_corrections as corrections
from . import test_feedback as feedback
from . import test_feedback_correction as correction
from . import test_runtime_maintenance as maintenance
from .test_calculation_browser import browser

base_db = correction.base_db
db = correction.db
client = correction.client


def test_feedback_maintenance_workbench(client, db):
    dataset, body, candidate = correction.current_request(client, db)
    prior = maintenance.launch(client, body)
    source = feedback.proof_source(client)
    material = {
        "kind": "correction",
        "dataset": dataset,
        "previous": candidate["expectedSelection"],
        "correction": candidate["correction"],
        "basis": "change",
        "observedAt": datetime.now(UTC).isoformat(),
    }
    (ref,), _ = feedback.stage(client, source, [material])
    data = browser(
        db.settings,
        script="correction",
        dataset=dataset,
        material=ref,
        candidate=candidate,
        task=prior["taskRef"],
        run=prior["runRef"],
        prior=prior["outputs"][0]["selectionRef"],
        target=body["evaluation"]["outputs"][0]["adopt"],
        port=body["evaluation"]["outputs"][0]["key"],
        expires=body["expiresAt"],
        keys=list(corrections.DESC["fields"]),
    )
    assert data["verified"]["assessment"] and "adoption" not in data["verified"]
    assert data["applied"]["selectionRef"] == data["adopted"]["adoption"]["selection"]
    assert data["applied"]["impact"] == {
        "items": [
            {"taskRef": prior["taskRef"], "runRef": prior["runRef"], "port": "copy"}
        ],
        "truncated": False,
    }
    assert data["refreshed"]["impact"]["items"] == []
    assert data["refreshed"]["refreshed"]["items"] == [
        {"taskRef": prior["taskRef"], "runRef": data["run"]["runRef"], "port": "copy"}
    ]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (0,)
        assert tx.execute(
            "SELECT count(*) FROM ingestion.correction_adoption"
        ).fetchone() == (1,)
    assert (
        maintenance.collect(client, prior["outputs"][0]["resultRef"])[0]["meta"][
            "label"
        ]
        == "old"
    )
    assert (
        maintenance.collect(client, data["run"]["outputs"][0]["resultRef"])[0]["meta"][
            "label"
        ]
        == "new"
    )
