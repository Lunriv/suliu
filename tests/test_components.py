"""只复用同一完整分组端中已证明可配对的总和与有效数。"""

from copy import deepcopy

import pytest

from suliu import storage

from . import test_governance as g
from .test_calculations import post
from .test_materializations import later
from .test_sources import submit

base_db = g.db
client = g.client
SLOT = {"role": "groups"}
FACET = {"node": "partial", "port": "pieces"}


@pytest.fixture
def db(base_db):
    base_db.settings = base_db.settings.model_copy(
        update={"max_members": 80, "max_response_bytes": 32000}
    )
    return base_db


def grouped(client):
    text = {"value": {"type": "text"}}
    metric = {
        "value": {
            "type": "decimal",
            "precision": 8,
            "scale": 2,
            "dimension": "d",
            "unit": "u",
            "additive": True,
        },
        "nullable": True,
    }
    model = {
        "fields": {"class": text, "amount": metric},
        "grain": "event",
        "ordered": False,
    }
    binding = g.setup_source(client, descriptor=model)
    rows = (
        [{"class": "a", "amount": "10.00"}] * 10
        + [{"class": "b", "amount": "30.00"}] * 30
        + [{"class": "b", "amount": None}]
    )
    source = submit(client, binding, rows, count=len(rows))["submission"]
    g.grant(client, "domain", None, {"actions": ["evaluate", "retain"]})
    paths = [["class"], ["amount"]]
    grant = g.grant(
        client,
        "submission",
        source,
        {
            "read": paths,
            "describe": paths,
            "count": True,
            "project": paths,
            "expression": paths,
            "disclose": paths,
            "recipient": "user",
        },
    )
    slot = {"role": "rows"}
    node = {
        "key": "partial",
        "port": "pieces",
        "source": slot,
        "groups": [{"key": "bucket", "path": ["class"]}],
        "measures": [
            {"key": "total", "op": "sum", "path": ["amount"]},
            {"key": "valid", "op": "count", "path": ["amount"]},
            {"key": "mean", "op": "avg", "path": ["amount"]},
        ],
    }
    return {
        "definition": {
            "inputs": [slot],
            "nodes": [node],
            "outputs": [{"key": "pieces", "source": FACET}],
        },
        "inputs": [{"source": slot, "target": {"kind": "source_slice", "ref": source}}],
        "outputs": [{"key": "pieces", "mode": "reference", "expiresAt": later()}],
    }, grant["grant"]


def totals(client):
    req, _ = grouped(client)
    return post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]


def average(ref):
    return {
        "definition": {
            "inputs": [SLOT],
            "nodes": [
                {
                    "key": "merge",
                    "port": "overall",
                    "source": SLOT,
                    "measures": [
                        {
                            "op": "avg",
                            "key": "mean",
                            "path": ["total"],
                            "denominator": ["valid"],
                        }
                    ],
                }
            ],
            "outputs": [
                {"key": "combined", "source": {"node": "merge", "port": "overall"}}
            ],
        },
        "inputs": [{"source": SLOT, "target": {"kind": "result", "ref": ref}}],
        "outputs": [{"key": "combined"}],
    }


def test_average_from_actual_components_and_authorized_residual_calculation(
    client, monkeypatch
):
    req, grant = grouped(client)
    ref = post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]
    run = average(ref)
    execute = run["definition"]["nodes"][0]
    direct = deepcopy(req)
    direct["definition"]["nodes"].append(execute | {"source": FACET})
    direct["definition"]["outputs"] = run["definition"]["outputs"]
    direct["outputs"] = run["outputs"]
    expected = [{"mean": "25.00"}]
    assert (
        post(client, "evaluations", {"evaluation": direct})["outputs"][0]["rows"]
        == expected
    )
    before = storage.open_read

    def retained_only(tx, source, *a, **kw):
        assert isinstance(source, storage.ProducedSlice)
        return before(tx, source, *a, **kw)

    monkeypatch.setattr(storage, "open_read", retained_only)
    result = post(client, "evaluations", {"evaluation": run})["outputs"][0]
    assert result["rows"] == expected and result["shape"] == "record"
    assert result["descriptor"]["fields"]["mean"]["value"]["unit"] == "u"
    assert result["evidence"]["groups"][0]["measures"]["mean"]["denominator"] == "40"
    residual = deepcopy(run)
    residual["definition"]["nodes"] = [
        {
            "key": "merge",
            "source": SLOT,
            "ports": [
                {
                    "key": "overall",
                    "predicate": {"op": "gt", "args": [["valid"], {"literal": 10}]},
                    "outputs": [{"key": "n", "expr": ["total"]}],
                }
            ],
        }
    ]
    g.grant(client, "domain", None, {"actions": ["evaluate"]}, token="viewer")
    g.grant(
        client,
        "result",
        ref,
        {
            "read": [["total"], ["valid"]],
            "describe": [["valid"]],
            "project": [["total"]],
            "disclose": [["total"]],
            "recipient": "viewer",
            "filters": [{"path": ["valid"], "op": "gt", "value": 10}],
        },
        token="viewer",
    )
    assert post(client, "evaluations", {"evaluation": residual}, token="viewer")[
        "outputs"
    ][0]["rows"] == [{"n": "900.00"}]
    denied = deepcopy(residual)
    denied["definition"]["nodes"][0]["ports"][0]["predicate"]["args"][1]["literal"] = 9
    post(client, "evaluations", {"evaluation": denied}, 403, "viewer")
    execute["measures"][0]["path"] = ["mean"]
    assert (
        post(client, "evaluations", {"evaluation": run}, 422)["reason"]
        == "unproven_components"
    )
    g.change(client, grant, None)
    post(client, "evaluations", {"evaluation": residual}, 404, "viewer")


def test_no_pairing_across_eligibility_or_ungranted_groups(client):
    req, _ = grouped(client)
    values = req["definition"]["nodes"][0]["measures"]
    wrong = deepcopy(req)
    wrong["definition"]["nodes"][0]["measures"][1].pop("path")
    ref = post(client, "evaluations", {"evaluation": wrong})["outputs"][0]["resultRef"]
    assert (
        post(client, "evaluations", {"evaluation": average(ref)}, 422)["reason"]
        == "unproven_components"
    )
    values[1]["where"] = {"path": ["class"], "value": "a"}
    ref = post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]
    assert (
        post(client, "evaluations", {"evaluation": average(ref)}, 422)["reason"]
        == "unproven_components"
    )
    del values[1]["where"]
    ref = post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]
    fields = [["total"], ["valid"]]
    g.grant(client, "domain", None, {"actions": ["evaluate"]}, token="viewer")
    g.grant(
        client,
        "result",
        ref,
        {
            "read": fields,
            "expression": fields,
            "positions": [0],
            "disclose": fields,
            "recipient": "viewer",
        },
        token="viewer",
    )
    run = average(ref)
    assert (
        post(client, "evaluations", {"evaluation": run}, 409, "viewer")["reason"]
        == "incomplete_input"
    )
    run["definition"]["nodes"][0]["requireComplete"] = False
    assert (
        post(client, "evaluations", {"evaluation": run}, 422, "viewer")["reason"]
        == "unproven_components"
    )
