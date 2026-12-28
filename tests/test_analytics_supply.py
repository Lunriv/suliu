"""计算结果作为供应内容时，一并保留正式端口、原生产或虚拟展开。"""

from copy import deepcopy

import pytest

from . import test_adoption as a
from . import test_derived_adoption as adopted
from . import test_evolution as evolution
from . import test_governance as g
from . import test_releases as releases
from . import test_retirement as retirement
from . import test_supply as supply
from . import test_virtual as virtual
from .test_analytics_production import production
from .test_calculations import post
from .test_lineage import authorize, inventory, stop, trace
from .test_managed import request
from .test_materializations import later
from .test_runtime_maintenance import source as next_input
from .test_service import query

base_db, db, client = a.base_db, a.db, g.client


def publish(api, store, dynamic):
    if dynamic:
        _, model, req, target, _, _ = virtual.start(api, store, publish=True)
        dataset = target["dataset"]
        content = virtual.choose(api, target, req)["content"]
        supply.consumer(api, dataset, model)
        ref = releases.prepare(
            api, dataset, content, supply=supply.WINDOW, virtual=True
        )
        selection = releases.choose(api, ref["manifest"]["release"])
    else:
        req, model, _ = adopted.scenario(api, store)
        adopted.permit_transform(api, store)
        content = post(api, "evaluations", {"evaluation": req})["outputs"][0]["content"]
        dataset = req["outputs"][0]["adopt"]["dataset"]
        supply.permit(api, dataset)
        supply.consumer(api, dataset, model)
        selection = supply.publish(api, dataset, content)
    return dataset, model, req["inputs"][0]["target"]["ref"], content, selection


@pytest.mark.parametrize("dynamic", [False, True])
def test_actual_supply_links_release_and_original_scope(client, db, dynamic):
    dataset, model, source, content, selection = publish(client, db, dynamic)
    authorize(client)
    retirement.permit(client, model)
    body = supply.request(client, dataset, repeat=True)
    assert not trace(client, source)["items"]
    result = query(client, body, token="owner")
    delivery = result["deliveryRef"]
    release = selection["manifest"]["release"]
    chosen = selection["selection"]
    for ref, kind in (
        (delivery, "delivery"),
        (release, "release"),
        (chosen, "supply_selection"),
        (dataset, "dataset"),
        (content, "content"),
        (source, "submission"),
    ):
        page = trace(client, ref, kind)
        assert page["provided"] == 1 and page["inputs"] == 2
        (row,) = page["items"]
        assert row["supplySelection"] == chosen and row["release"] == release
        assert [j["content"] for j in row["supplyInputs"]] == [content, content]
        assert [j["providedPositions"] for j in row["supplyInputs"]] == [[0, 1], [0, 1]]
        assert {j["role"] for j in row["processingInputs"]} == {
            j["role"] for j in row["supplyInputs"]
        }
        if ref == delivery:
            for j in row["processingInputs"]:
                if dynamic:
                    assert j["evaluation"]["inputs"][0]["submission"] == source
                else:
                    (origin,) = production(client, content, "content", backward=True)[
                        "items"
                    ]
                    assert j["producer"] == origin["productionRef"]
                    assert origin["inputs"][0]["submission"] == source
    update = evolution.revision(client, db, model, a.MODEL)
    evolution.permit(client, update)
    for direction in ("reader", "writer"):
        pair = (model, update) if direction == "writer" else (update, model)
        uses = evolution.collect(client, *pair, baseline=direction)
        assert uses[content]["kind"] == "content"
        assert uses[delivery]["confirmed"] and uses[delivery]["status"] != "affected"
        assert any(op.get("path") == ["v"] for op in uses[delivery]["operations"])
    impact = retirement.decide(client, model)["impact"]
    assert impact["confirmed"] == 1 and impact["releases"] == 1
    assert impact["productions"] == int(not dynamic)
    order = stop(client, source, {"path": ["v"]})
    assert inventory(client, order)["pendingExternal"] == 1
    query(client, body, token="owner", status=403)


def test_one_production_two_retained_adoptions_and_scoped_use(client, db):
    _, model, req, target, _, _ = virtual.start(client, db)
    authorize(client)
    retirement.permit(client, model)
    ref = req["inputs"][0]["target"]["ref"]
    req["outputs"] = [{"key": "port", "mode": "reference", "expiresAt": later()}]
    saved = post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]
    second, opts = a.create(client, model, key="copy")
    adopted.viewer(client, "dataset", second)
    first = target["dataset"]
    use = {
        "requirement": target["requirement"],
        "expectedSelection": None,
        "basis": "verified",
        "modelRevision": model,
        "resultRef": saved,
    }
    choices = [
        a.adopt(client, first, use),
        a.adopt(client, second, opts | {"resultRef": saved}),
    ]
    uses = production(client, ref, "submission")
    assert uses["matched"] == 3
    (original,) = [item for item in uses["items"] if item["result"] == saved]
    assert original["adoptedResult"] is None and original["selection"] is None
    for selected in choices:
        stages = production(client, selected["content"], "content", backward=True)
        assert stages["matched"] == 2
        (acceptance,) = [p for p in stages["items"] if p["adoptedResult"] == saved]
        assert acceptance["selection"] == selected["selection"]
        (edge,) = acceptance["inputs"]
        assert edge["result"] == saved and edge["producer"] == original["productionRef"]
        assert edge["readPositions"] == [0, 1]
    emitted = {
        query(client, request(client, key), token="viewer")["deliveryRef"]
        for key in (first, second)
    }
    for kind, anchor in (("submission", ref), ("result", saved)):
        assert {
            i["deliveryRef"] for i in trace(client, anchor, kind)["items"]
        } == emitted
    impact = retirement.decide(client, model)["impact"]
    assert impact["productions"] == 1 and impact["retainedAdoptions"] == 2
    assert impact["confirmed"] == 2
    update = evolution.revision(client, db, model, a.MODEL)
    evolution.permit(client, update)
    history = evolution.collect(client, update, model)
    assert {
        i["selection"] for i in history.values() if i["adoptedResult"] == saved
    } == {v["selection"] for v in choices}
    blocked = stop(client, saved, {"path": ["v"], "position": 1}, kind="result")
    assert inventory(client, blocked)["pendingExternal"] == 2


def test_dynamic_virtual_history_tracks_both_selections_without_rebinding(client, db):
    binding, model, req, target, _, _ = virtual.start(client, db)
    authorize(client)
    retirement.permit(client, model)
    ref = req["inputs"][0]["target"]["ref"]
    base = deepcopy(req)
    base["outputs"] = [{"key": "port", "mode": "adopt", "adopt": target}]
    (first,) = post(client, "evaluations", {"evaluation": base})["outputs"]
    dataset, rules = a.create(client, model, key="dynamic")
    rule = {"dataset": dataset, "requirement": rules["requirement"], "previous": None}
    virtual.authorize(client, db, rule)
    req["inputs"][0]["target"] = {"kind": "dataset", "ref": target["dataset"]}
    current = virtual.choose(client, rule, req)
    spec = request(client, dataset)
    before = query(client, spec, token="viewer")["deliveryRef"]
    newref, _ = next_input(client, binding, target["dataset"], ("only",))
    base["inputs"][0]["target"]["ref"] = newref
    target["previous"] = first["selection"]
    (second,) = post(client, "evaluations", {"evaluation": base})["outputs"]
    after = query(client, spec, token="viewer")["deliveryRef"]
    for actual, src, fixed in ((before, ref, first), (after, newref, second)):
        (row,) = trace(client, actual, "delivery")["items"]
        (material,) = row["processingInputs"]
        (prior,) = material["evaluation"]["inputs"]
        assert (
            prior["content"] == fixed["content"]
            and prior["selection"] == fixed["selection"]
        )
        (history,) = trace(client, src)["items"]
        assert history["deliveryRef"] == actual
    update = evolution.revision(client, db, model, a.MODEL)
    evolution.permit(client, update)
    history = evolution.collect(client, update, model)
    rule_use = history[current["selection"]]
    assert rule_use["dynamic"] and rule_use["current"] and rule_use["kind"] == "virtual"
    assert {before, after} <= history.keys()
    assert inventory(client, stop(client, ref))["pendingExternal"] == 1
    assert query(client, spec, token="viewer")["result"] == [{"out": "only"}]
