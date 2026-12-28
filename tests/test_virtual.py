"""规则本身不持有物理数据。当前选择与固定前态分别解析，交接固定当次依据。"""

from copy import deepcopy

from suliu.computation import engine

from . import test_adoption as a
from . import test_governance as g
from . import test_registry as reg
from . import test_releases as releases
from . import test_supply as s
from .test_calculations import post
from .test_derived_adoption import FIELDS, viewer
from .test_managed import request
from .test_runtime_maintenance import maintain, source
from .test_service import get, query

base_db = a.base_db
db = a.db
client = g.client


def replace_actions(client, db, ref, actions, **more):
    with db.transaction() as tx:
        ids = tx.execute(
            "SELECT id FROM governance.grant_record WHERE subject='user' AND dataset_id=%s",
            (ref,),
        ).fetchall()
    assert len(ids) == 1
    g.change(client, str(ids[0][0]), None)
    g.grant(client, "dataset", ref, {"actions": actions, **more})


def start(client, db, *, publish=False, decimal=None, ordered=False):
    descriptor = a.MODEL | {"fields": {"v": {"value": decimal}}} if decimal else a.MODEL
    if ordered:
        descriptor = descriptor | {"ordered": True}
    binding, model = a.setup(client, db, descriptor)
    target = a.create(client, model)
    ref, grant = source(
        client, binding, target[0], ("2", "4") if decimal else ("u", "z")
    )
    req = maintain(("port", ref, target, None))["evaluation"]
    with db.transaction() as tx:
        (old,) = tx.execute(
            "SELECT id FROM governance.grant_record WHERE subject='user' AND permissions->'actions' ? 'register_dataset'"
        ).fetchone()
    g.change(client, str(old), None)
    g.grant(
        client,
        "domain",
        None,
        {
            "actions": [
                "register_dataset",
                "register_computation",
                "evaluate",
                "retain",
                "issue_quality",
            ]
        },
    )
    doc = post(
        client,
        "computations",
        {"namespace": "n", "shortKey": "c", "definition": req.pop("definition")},
        201,
    )
    req["revision"] = doc["revision"]
    g.grant(
        client,
        "calculation",
        doc["revision"],
        {"actions": ["call", "stop_calculation"]},
    )
    target = req["outputs"][0].pop("adopt")
    req["outputs"] = [{"key": "port"}]
    authorize(client, db, target, publish=publish)
    return binding, model, req, target, grant, doc


def authorize(client, db, target, *, publish=False):
    replace_actions(
        client,
        db,
        target["dataset"],
        ["register_virtual", "adopt", "manage_dataset", "list", "verify_delivery"],
        read=FIELDS,
        project=FIELDS,
        expression=FIELDS,
        count=True,
        describe=FIELDS,
        disclose=FIELDS,
        recipient="user",
    )
    if publish:
        s.permit(client, target["dataset"])
    else:
        viewer(client, "dataset", target["dataset"])


def choose(client, target, req, status=200):
    content = {k: v for k, v in target.items() if k != "dataset"}
    return post(
        client,
        f"targets/{target['dataset']}/changes",
        content
        | {
            "kind": "dataset",
            "action": "register_virtual",
            "evaluation": req,
            "scope": ["batch"],
        },
        status,
    )


def test_register_and_discover_without_evaluating(client, db, monkeypatch):
    from .test_quality import reads

    _binding, _model, req, target, grant, _doc = start(client, db)
    scans = reads(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(
            engine,
            "execute",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("metadata only")
            ),
        )
        version = choose(client, target, req)
        spec = request(client, target["dataset"])
        assert scans == []
        with db.transaction() as tx:
            assert tx.execute(
                """SELECT (SELECT count(*) FROM runtime.usage),
                          (SELECT count(*) FROM runtime.charge),
                          (SELECT count(*) FROM service.handoff)"""
            ).fetchone() == (0, 0, 0)
            assert tx.execute(
                "SELECT member_count,coverage FROM storage.revision WHERE id=%s",
                (version["content"],),
            ).fetchone() == (None, "unknown")
            assert tx.execute(
                "SELECT count(*) FROM storage.representation WHERE content_id=%s",
                (version["content"],),
            ).fetchone() == (0,)
    value = query(client, spec, token="viewer")
    assert scans
    assert value["result"] == [{"out": "u"}, {"out": "z"}]
    with db.transaction() as tx:
        (evidence,) = tx.execute(
            "SELECT input_scope->'evaluation' FROM service.delivery_input WHERE delivery_id=%s",
            (value["deliveryRef"],),
        ).fetchone()
        assert (
            evidence["inputs"][0]["submission_id"] == req["inputs"][0]["target"]["ref"]
        )
        assert evidence["count"] == 2 and evidence["output"] == "port"
    g.change(client, grant, None)
    query(client, spec, token="viewer", status=404)
    assert (
        get(client, "deliveries/" + value["deliveryRef"], token="viewer")[
            "providedMembers"
        ]
        == 2
    )


def test_virtual_subcomputations_share_resources_and_never_truncate_to_fit(client, db):
    from fastapi.testclient import TestClient

    from suliu.api import create_app

    _, _, req, target, _, _ = start(client, db)
    choose(client, target, req)
    reply = post(client, "evaluations", {"evaluation": req})
    single = reply["outputs"][0]
    assert not single.get("evidence")
    with db.transaction() as tx:
        (work,) = tx.execute(
            """SELECT (query_basis#>>'{evidence,port,steps,0,metrics,work}')::int
            FROM service.handoff WHERE id=%s""",
            (reply["deliveryRef"],),
        ).fetchone()
    cost = len(single["rows"]) + work
    nested = deepcopy(req)
    nested["inputs"][0]["target"] = {"kind": "dataset", "ref": target["dataset"]}
    nested["outputs"][0]["limit"] = 1
    assert post(client, "evaluations", {"evaluation": nested})["outputs"][0][
        "truncated"
    ]
    settings = db.settings.model_copy(update={"max_calculation_work": cost})
    with TestClient(create_app(settings, authenticate=g.identify)) as limited:
        assert get(limited, "capabilities")["constraints"]["maxCalculationWork"] == cost
        assert (
            post(limited, "evaluations", {"evaluation": req})["outputs"][0]["rows"]
            == single["rows"]
        )
        assert (
            post(limited, "evaluations", {"evaluation": nested}, 422)["reason"]
            == "work_limit"
        )
    settings = db.settings.model_copy(update={"max_calculation_bytes": 1})
    with TestClient(create_app(settings, authenticate=g.identify)) as limited:
        assert (
            post(limited, "evaluations", {"evaluation": req}, 422)["reason"]
            == "calculation_byte_limit"
        )


def test_dynamic_current_and_historical_content(client, db):
    binding, model, req, target, _, _ = start(client, db)
    base = deepcopy(req)
    base["outputs"] = [{"key": "port", "mode": "adopt", "adopt": target}]
    (one,) = post(client, "evaluations", {"evaluation": base})["outputs"]
    consumers = []
    for i, fixed in enumerate((False, True)):
        key, props = a.create(client, model, key=f"rule{i}")
        change = {"dataset": key, "requirement": props["requirement"], "previous": None}
        authorize(client, db, change)
        current = deepcopy(req)
        current["inputs"][0]["target"] = (
            {"kind": "content", "ref": one["content"], "dataset": target["dataset"]}
            if fixed
            else {"kind": "dataset", "ref": target["dataset"]}
        )
        if fixed:
            g.grant(
                client,
                "content",
                one["content"],
                {
                    "actions": ["list"],
                    "read": FIELDS,
                    "describe": FIELDS,
                    "project": FIELDS,
                    "disclose": FIELDS,
                    "recipient": "user",
                },
            )
        choose(client, change, current)
        consumers.append(request(client, key))
    initial = [query(client, spec, token="viewer") for spec in consumers]
    assert initial[0]["result"] == initial[1]["result"] == [{"out": "u"}, {"out": "z"}]
    newref, _ = source(client, binding, target["dataset"], ("single",))
    base["inputs"][0]["target"]["ref"] = newref
    target["previous"] = one["selection"]
    (two,) = post(client, "evaluations", {"evaluation": base})["outputs"]
    assert query(client, consumers[0], token="viewer")["result"] == [{"out": "single"}]
    assert query(client, consumers[1], token="viewer")["result"] == initial[0]["result"]
    current["inputs"][0]["target"] = {"kind": "dataset", "ref": target["dataset"]}
    error = choose(client, target | {"previous": two["selection"]}, current, 422)
    assert error["reason"] == "cyclic_reference"
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT input_scope#>>'{evaluation,inputs,0,content_id}' FROM service.delivery_input WHERE delivery_id=%s",
            (initial[0]["deliveryRef"],),
        ).fetchone() == (one["content"],)


def test_virtual_release_requires_explicit_agreement_and_actual_population(client, db):
    _binding, model, req, target, _, _ = start(client, db, publish=True)
    key = target["dataset"]
    rule = {"stage": "publication", "expected": 2, "purpose": "use"}
    props = a.change(client, key, target, {"quality": rule})
    version = choose(client, props, req)
    s.consumer(client, key, model)
    releases.prepare(client, key, version["content"], supply=s.WINDOW, status=409)
    prepared = releases.prepare(
        client, key, version["content"], supply=s.WINDOW, virtual=True
    )
    assert prepared["manifest"]["items"][0]["virtual"]
    selection = releases.choose(client, prepared["manifest"]["release"])
    assert selection["evidence"][0]["judgment"] is None
    body = s.request(client, key)
    result = query(client, body, token="owner")
    assert result["outputs"][0]["result"] == [{"x0": "u"}, {"x0": "z"}]
    with db.transaction() as tx:
        scope = tx.execute(
            "SELECT input_scope->'evaluation' FROM service.delivery_input WHERE delivery_id=%s AND content_id IS NOT NULL",
            (result["deliveryRef"],),
        ).fetchone()[0]
        assert scope["quality"][0]["verdict"] == "passed"
    a.change(client, key, props, {"quality": rule | {"expected": 3}})
    query(client, body, token="owner", status=409)


def test_virtual_mean_must_reprove_valid_count_even_for_identical_means(client, db):
    decimal = {
        "type": "decimal",
        "precision": 8,
        "scale": 0,
        "additive": True,
        "dimension": "number",
        "unit": "u",
    }
    binding, _, req, target, _, _ = start(client, db, decimal=decimal)
    base = deepcopy(req)
    base["outputs"] = [{"key": "port", "mode": "adopt", "adopt": target}]
    (one,) = post(client, "evaluations", {"evaluation": base})["outputs"]
    g.grant(
        client,
        "content",
        one["content"],
        {
            "actions": ["list"],
            "read": FIELDS,
            "count": True,
            "describe": FIELDS,
            "project": FIELDS,
            "expression": FIELDS,
            "disclose": FIELDS,
            "recipient": "user",
        },
    )
    descriptor = {
        "grain": "global",
        "ordered": False,
        "fields": {"v": {"value": decimal | {"additive": False}, "nullable": True}},
    }
    issued = reg.post(
        client,
        "definitions",
        reg.draft(descriptor) | {"shortKey": "mean"},
        g.A,
        status=201,
    )
    reg.allow_revision(client, issued)
    reg.issue(client, issued)
    model = issued["revision"]
    g.grant(client, "revision", model, {"actions": ["bind", "compare"]})
    slot = req["inputs"][0]["source"]
    numbers = {"node": "numbers", "port": "items"}
    spec = {
        "inputs": [slot],
        "nodes": [
            {
                "key": "numbers",
                "source": slot,
                "ports": [{"key": "items", "outputs": [{"key": "n", "expr": ["v"]}]}],
            },
            {
                "key": "stat",
                "port": "global",
                "source": numbers,
                "measures": [{"key": "v", "op": "avg", "path": ["n"]}],
            },
            {
                "key": "population",
                "port": "size",
                "source": numbers,
                "scalar": True,
                "measures": [{"key": "n", "op": "count", "path": ["n"]}],
            },
            {
                "key": "check",
                "ports": [
                    {
                        "key": "enough",
                        "expr": {
                            "op": "ge",
                            "args": [
                                {"node": "population", "port": "size"},
                                {"literal": 2},
                            ],
                        },
                    }
                ],
            },
        ],
        "outputs": [
            {
                "key": "port",
                "source": {"node": "stat", "port": "global"},
                "requires": [{"node": "check", "port": "enough"}],
            }
        ],
    }
    definition = post(
        client,
        "computations",
        {"namespace": "n", "shortKey": "limit", "definition": spec},
        201,
    )
    req["revision"] = definition["revision"]
    g.grant(client, "calculation", req["revision"], {"actions": ["call"]})
    specs = []
    for i, address in enumerate(
        (
            {"kind": "content", "ref": one["content"], "dataset": target["dataset"]},
            {"kind": "dataset", "ref": target["dataset"]},
        )
    ):
        key, props = a.create(client, model, key=f"aggregate{i}")
        change = {"dataset": key, "previous": None, "requirement": props["requirement"]}
        authorize(client, db, change)
        req["inputs"][0]["target"] = address
        choose(client, change, req)
        specs.append(request(client, key))
    for spec in specs:
        assert query(client, spec, token="viewer")["result"] == [{"out": "3"}]
    single, _ = source(client, binding, target["dataset"], ("3",))
    base["inputs"][0]["target"]["ref"] = single
    target["previous"] = one["selection"]
    post(client, "evaluations", {"evaluation": base})
    assert query(client, specs[0], token="viewer")["result"] == [{"out": "3"}]
    error = query(client, specs[1], token="viewer", status=422)
    assert error["reason"] == "condition_not_proved"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (3,)


def test_pinned_prior_content_can_produce_successor_for_same_dataset(client, db):
    _, _, req, target, _, _ = start(client, db)
    destination = target["dataset"]
    req["outputs"] = [{"key": "port", "mode": "adopt", "adopt": target}]
    first = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    old = first["content"]
    g.grant(
        client,
        "content",
        old,
        {
            "actions": ["list"],
            "read": FIELDS,
            "describe": FIELDS,
            "project": FIELDS,
            "disclose": FIELDS,
            "recipient": "user",
        },
    )
    req["inputs"][0]["target"] = {"kind": "content", "dataset": destination, "ref": old}
    target["previous"] = first["selection"]
    successor = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    assert successor["content"] != old and successor["selection"] != first["selection"]
    actual = query(client, request(client, destination), token="viewer")
    assert actual["result"] == [{"out": "u"}, {"out": "z"}]
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT i.content_id::text FROM computation.production p
            JOIN computation.production_input i ON i.production_id=p.ref
            WHERE p.content_id=%s""",
            (successor["content"],),
        ).fetchall() == [(old,)]
    proposed = req | {"outputs": [{"key": "port"}]}
    proposed["inputs"] = [
        {**req["inputs"][0], "target": {"kind": "dataset", "ref": destination}}
    ]
    assert (
        choose(client, target | {"previous": successor["selection"]}, proposed, 422)[
            "reason"
        ]
        == "cyclic_reference"
    )


def test_one_slice_across_execution_sites_virtual_selection_and_relayout(client, db):
    from uuid import UUID

    from suliu import materializations, storage
    from suliu.computation.relational import summary_add
    from suliu.model.descriptor import FieldSpec

    from .test_materializations import later
    from .test_service import known

    decimal = {
        "type": "decimal",
        "dimension": "quantity",
        "unit": "u",
        "precision": 23,
        "scale": 4,
        "additive": True,
    }
    binding, _, req, target, _, _ = start(client, db, decimal=decimal, ordered=True)
    numbers = ["9007199254740993.0100", "-0.0025", "9007199254740993.0100"]
    original, grant = source(client, binding, target["dataset"], numbers)
    req["inputs"][0]["target"]["ref"] = original
    direct = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    rows = [{"v": n} for n in numbers]
    assert direct["rows"] == rows and direct["coverage"] == "complete"
    assert direct["descriptor"]["grain"] == "entry" and direct["descriptor"]["ordered"]
    assert direct["descriptor"]["fields"]["v"]["value"] == decimal
    operands = [(r["v"], r["v"]) for r in direct["rows"]]
    field = FieldSpec.model_validate(direct["descriptor"]["fields"]["v"])
    expected = ["18014398509481986.0200", "-0.0050", "18014398509481986.0200"]
    with db.transaction() as tx:
        measured = summary_add(field, field, operands, tx=tx)
        assert measured == summary_add(field, field, operands)
        assert measured[1] == expected and measured[0].value.scale == 4
    calculation = known(original, ("v",))
    calculation["projection"][0]["add"] = ["v"]
    sql = query(client, calculation)
    assert sql["result"] == [{"c0": v} for v in expected]
    rule = choose(client, target, req)
    view = request(client, target["dataset"])
    selected = query(client, view, token="viewer")
    assert selected["result"] == [{"out": n} for n in numbers]
    assert selected["descriptor"]["fields"]["out"]["value"] == decimal
    assert selected["descriptor"]["ordered"] and selected["coverage"] == "complete"
    assert not selected["truncated"]
    keep = req | {
        "outputs": [{"key": "port", "mode": "reference", "expiresAt": later()}]
    }
    retained = post(client, "evaluations", {"evaluation": keep})["outputs"][0]
    result = retained["resultRef"]
    claim = {"kind": "result", "resultRef": result}
    for layout in ("original", "changed"):
        if layout == "changed":
            with db.transaction() as tx:
                saved = materializations.complete_result(tx, g.ctx(), UUID(result))
                payload = saved.read(tx, 10)
                changed = storage.prepare_representation(
                    tx,
                    result=UUID(result),
                    members=dict(zip(payload.positions, payload.members, strict=True)),
                    shared={},
                    decision=saved.prior.ref,
                    order=(2, 0, 1),
                    until=saved.saved.expires,
                )
                assert changed.id != saved.fixed.representation.id
                storage.activate_representation(tx, changed)
        result_port = post(client, "deliveries", claim)["outputs"][0]
        assert result_port["rows"] == rows
        assert result_port["descriptor"] == direct["descriptor"]
        assert result_port["coverage"] == direct["coverage"]
        assert result_port["changes"] == direct["changes"]
        assert get(client, "results/" + result)["expiresAt"] == retained["expiresAt"]
        post(client, "deliveries", claim, 404, token="viewer")
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (1,)
        assert tx.execute(
            "SELECT revision_id::text FROM storage.adoption WHERE dataset_id=%s",
            (target["dataset"],),
        ).fetchone() == (rule["content"],)
    g.change(client, grant, None)
    post(client, "deliveries", claim, 404)
    query(client, view, token="viewer", status=404)
    query(client, calculation, status=404)
