"""按实际展开的虚拟版验证观察、额度与影响清单。"""

from uuid import UUID

from suliu import derived
from suliu.model.registry import resolve_model

from . import test_analytics as analysis
from . import test_analytics_exploration as exploration
from . import test_governance as g
from .permissions import grant
from .test_analytics_production import production, retained
from .test_calculations import request_for
from .test_lineage import authorize, inventory, stop, trace
from .test_retrieval import TEXT, access, call, load, source
from .test_service import get

db = analysis.db
client = analysis.client


ACTIONS = [
    *exploration.ACTIONS,
    "register_dataset",
    "register_computation",
    "evaluate",
    "retain",
    "search",
]


def virtual(client, db, *, max_members=8, batch=None):
    if batch:
        binding, item, rights = batch
        fields = ("id", "x")
    else:
        binding = source(client, {"x": analysis.AMOUNT, "note": TEXT}, ACTIONS)
        item, rights = load(
            client, binding, [{"x": "9", "note": "trail"}, {"x": "11", "note": "plain"}]
        )
        fields = ("x", "note")
    with db.transaction() as tx:
        model = resolve_model(tx, g.A, revision=UUID(binding["contractRevision"]))
    revision = str(model.revision)
    grant(client, "revision", revision, {"actions": ["bind", "compare"]})
    src = item["target"]["ref"]
    req = request_for(src, "x")
    req["definition"]["nodes"][0]["ports"][0]["outputs"] = [
        {"key": k, "expr": [k]} for k in fields
    ]
    computation = call(
        client,
        "computations",
        {"namespace": "n", "shortKey": "measure", "definition": req.pop("definition")},
        201,
    )
    req["revision"] = rev = computation["revision"]
    grant(client, "calculation", rev, {"actions": ["call"]})
    dataset = call(
        client,
        "datasets",
        {
            "namespace": "n",
            "stableKey": "virtual",
            "modelRevision": revision,
            "requirements": {},
            "scope": ["definition"],
        },
        201,
    )
    ref = dataset["dataset"]
    grant(
        client,
        "dataset",
        ref,
        access([[k] for k in fields])
        | {
            "actions": ["register_virtual", "list", "verify_delivery"],
            "maxMembers": max_members,
        },
    )
    fixed = call(
        client,
        f"targets/{ref}/changes",
        {
            "kind": "dataset",
            "action": "register_virtual",
            "previous": None,
            "requirement": dataset["requirement"],
            "evaluation": req,
            "scope": ["batch"],
        },
    )
    authorize(client)
    target = {
        "role": "dataset",
        "ordinal": 0,
        "target": {"kind": "dataset", "ref": ref},
    }
    return target, fixed["content"], rev, src, rights


def test_virtual_expansion_rechecks_actual_inputs_and_source_withdrawal(client, db):
    current, content, rev, src, _ = virtual(client, db)
    assert not trace(client, src)["matched"]
    result = analysis.analyze(client, current, criterion=analysis.RULE)
    assert result["result"]["mean"] == "10" and result["verdict"] == "supported"
    hit = call(
        client,
        "queries",
        {"kind": "search", "inputs": [current], "text": ["note"], "query": "plain"},
    )
    assert hit["result"][0]["location"]["record"] == 1
    records = {hit["deliveryRef"], result["deliveryRef"]}
    for target, kind in (
        (src, "submission"),
        (rev, "calculation"),
        (content, "content"),
    ):
        history = trace(client, target, kind)
        assert {r["deliveryRef"] for r in history["items"]} == records
    (delivered,) = trace(client, hit["deliveryRef"], "delivery")["items"]
    (material,) = delivered["processingInputs"]
    assert material["content"] == content
    evidence = material["evaluation"]
    assert evidence["revisions"] == [rev] and evidence["output"] == "x"
    assert evidence["inputs"][0]["submission"] == src
    assert evidence["inputs"][0]["readPositions"] == [0, 1]
    assert evidence["inputs"][0]["memberUse"]["members"] == [0, 1]
    assert "_proof" not in str(evidence)
    assert "plain" not in str(evidence) and "trail" not in str(evidence)
    assert not production(client, content, "content", backward=True)["matched"]
    trace(client, content, "content", {"position": 0}, status=422)
    order = stop(client, src, {"path": ["x"]})
    assert inventory(client, order)["pendingExternal"] == 2
    analysis.analyze(client, current, status=403)


def test_virtual_input_projection_is_reserved_before_actual_expansion(
    client, db, monkeypatch
):
    with monkeypatch.context() as patch:
        patch.setattr(derived.Production, "evaluate", exploration.forbid_read)
        current, *_ = virtual(client, db, max_members=8)
        counts = exploration.budget(client, "observations", 7)
        jobs = exploration.budget(client, "evaluations", 10)
        deferred = exploration.explore(client, current)
        assert (
            deferred["state"] == "deferred" and deferred["reason"] == "budget_exhausted"
        )
    call(
        client,
        f"budgets/{counts}/changes",
        {
            "expectedRevision": 1,
            "ceiling": "8",
            "maxConcurrency": 8,
            "basis": "approved",
        },
    )
    reply = exploration.explore(client, current)
    assert reply["cost"] == {"observations": 2, "evaluations": 1}
    assert get(client, "budgets/" + counts)["settled"] == "2"
    assert get(client, "budgets/" + jobs)["settled"] == "1"


def test_retained_virtual_actual_provenance_and_impacted_delivery(client, db):
    current, content, rev, src, _ = virtual(client, db)
    req = request_for(content, "x")
    req["inputs"][0]["target"] = current["target"]
    ref = retained(client, req, "x")
    (parent,) = production(client, ref, "result", backward=True)["items"]
    (material,) = parent["inputs"]
    assert material["content"] == content
    assert material["evaluation"]["inputs"][0]["submission"] == src
    for target, kind in (
        (src, "submission"),
        (rev, "calculation"),
        (content, "content"),
    ):
        (matched,) = production(client, target, kind)["items"]
        assert matched["result"] == ref
    used = call(client, "deliveries", {"kind": "result", "resultRef": ref})
    assert trace(client, src)["items"][0]["deliveryRef"] == used["deliveryRef"]


def test_prior_virtual_measurement_does_not_count_as_unseen_holdout(client, db):
    binding = analysis.numeric_source(client, actions=ACTIONS)
    first, _ = analysis.batch(client, binding, 1, [8, 9])
    held, rights = analysis.batch(client, binding, 3, [9, 11])
    pending = analysis.reserve_claim(client, first, held)
    current, *_ = virtual(client, db, batch=(binding, held, rights))
    measured = analysis.analyze(client, current)
    assert measured["result"]["mean"] == "10"
    verdict = analysis.assess(client, pending, held)
    assert verdict["independence"] == "unproven"
    assert verdict["independentWindows"] == 0
