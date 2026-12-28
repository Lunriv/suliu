"""React 独立构造计算，另用公开 HTTP 和数据库核对交付及引用。"""

import json
import os
import subprocess
from pathlib import Path

import pytest

from . import test_governance as g
from . import test_masks as masks
from .public_client import PublicClient, decode_rows
from .test_calculations import computed, post, request_for
from .test_materializations import later, retain
from .test_postgres import running_server
from .test_service import get, permissions, service_app

db = g.db
client = g.client
ROOT = Path(__file__).parents[1]


def browser(settings, *, script="calculation", **args):
    if not (ROOT / "workbench/dist/index.html").is_file():
        pytest.skip("build workbench before running browser checks")
    with running_server(settings, service_app, prefix="/unit/platform") as http:
        child = subprocess.run(
            ["node", str(ROOT / f"workbench/tests/{script}.cjs")],
            input=json.dumps({"base": str(http.base_url).rstrip("/"), **args}),
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
            env=os.environ | {"NO_COLOR": "1"},
            timeout=150,
        )
        assert child.returncode == 0, child.stderr
        return json.loads(child.stdout)


def test_approved_masks_workbench(client, db):
    ref, _ = masks.masked_source(client)
    result = browser(db.settings, script="masks", ref=ref)
    assert result["answer"]["outputs"][0]["rows"] == [{"name": "***", "amount": "2.2"}]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (1,)
        assert tx.execute(
            "SELECT dependencies FROM service.output_input"
        ).fetchall() == [([["amount"], ["name"]],)]


def public_projection(api, ref, revision):
    public = PublicClient(api, domain="A", credentials={"user": "user"})
    root = public.call("getCapabilities")
    source = public.call("getCapabilities", target=ref)

    described = public.call(
        public.binding(root, "call", "describeCalculation"), route={"rev": revision}
    )
    (port,) = described["outputs"]
    (slot,) = port["inputs"]
    assert port["key"] == "name" and slot["paths"] == [["name"]]
    assert ["name"] in source["calculationInput"]["project"]
    assert source["target"] == {"kind": "source_slice", "ref": ref}
    reference = public.call(
        public.binding(root, "call", "evaluate"),
        evaluation={
            "revision": described["revision"],
            "inputs": [{"source": slot["source"], "target": source["target"]}],
            "outputs": [{"key": port["key"], "mode": "inline"}],
        },
    )
    proof = public.call(
        public.binding(source, "verify_delivery", "verifyDelivery"),
        route={"id": reference["deliveryRef"]},
    )
    assert proof["evidence"] == "L0" and proof["providedMembers"] == 2
    return reference


def test_calculation_workbench(client, db):
    source = g.setup_source(client)

    def batch(*names):
        rows = [
            {
                "name": name,
                "flag": "yes",
                "internal": "hide" if name == "third" else "keep",
                "object": {"label": "value", "flag": "secret"},
                "array": [],
            }
            for name in names
        ]
        return g.submit(client, source, rows, count=len(rows))["submission"]

    ref = batch("first", "second", "third")
    control = batch("unrelated")
    g.grant(client, "submission", control, permissions())
    g.grant(
        client,
        "domain",
        None,
        {"actions": ["evaluate", "register_computation", "retain"]},
    )
    grant = g.grant(client, "submission", ref, permissions())
    definition = computed("name", "flag")
    output, _ = definition["outputs"]
    definition["nodes"].append(
        {
            "key": "finish",
            "source": output["source"],
            "ports": [
                {"key": "out", "outputs": [{"key": "display", "expr": ["display"]}]}
            ],
        }
    )
    output["source"] = {"node": "finish", "port": "out"}
    fixed = post(
        client,
        "computations",
        {
            "namespace": "tests",
            "shortKey": "fixed",
            "definition": definition,
        },
        201,
    )
    revision = fixed["revision"]
    g.grant(client, "calculation", revision, {"actions": ["call"], "outputs": ["name"]})
    with running_server(db.settings, service_app) as api:
        reference = public_projection(api, ref, revision)
    values = [{"display": "first"}, {"display": "second"}]
    (port,) = reference["outputs"]
    assert decode_rows(port) == values
    evidence = browser(
        db.settings,
        ref=ref,
        control=control,
        revision=revision,
        expires=later(),
        grant=grant["grant"],
    )
    assert evidence["fixed"]["revision"] == reference["revision"] == revision
    assert evidence["fixed"]["outputs"] == reference["outputs"]
    assert evidence["fixedProof"]["providedMembers"] == 2
    assert evidence["controlBefore"]["result"] == [{"name": "unrelated"}]
    assert evidence["controlAfter"]["result"] == evidence["controlBefore"]["result"]
    assert (
        evidence["controlAfter"]["deliveryRef"]
        != evidence["controlBefore"]["deliveryRef"]
    )
    assert evidence["fixed"]["deliveryRef"] != reference["deliveryRef"]
    assert evidence["registration"]["number"] == 1
    assert evidence["registration"]["revision"] != revision
    assert evidence["inline"]["outputs"][0]["rows"] == [
        {"value": r["display"]} for r in values
    ]
    assert evidence["inline"]["outputs"][1]["shape"] == "scalar"
    assert "rows" not in evidence["retained"]["outputs"][0]
    assert "deliveryRef" not in evidence["retained"]
    for name in ("inline", "claimed", "rebound", "fixed"):
        proof = get(client, "deliveries/" + evidence[name]["deliveryRef"])
        assert proof["evidence"] == "L0"
        assert proof["providedMembers"] == (3 if name == "inline" else 2)
    assert (
        evidence["claimed"]["outputs"][0]["rows"]
        == evidence["rebound"]["outputs"][0]["rows"]
    )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (1,)
        assert (
            tx.execute(
                "SELECT count(*) FROM service.delivery_input WHERE result_id IS NOT NULL"
            ).fetchone()[0]
            >= 2
        )


def test_calculation_revision_workbench(client, db):
    source = str(g.load_batch(client))
    g.grant(client, "domain", None, {"actions": ["register_computation"]})
    g.grant(client, "submission", source, permissions())
    definition = computed("name", "flag")
    definition["parameters"] = [{"key": "label", "spec": {"value": {"type": "text"}}}]
    definition["nodes"][0]["ports"][0]["outputs"].append(
        {"key": "label", "expr": {"op": "trim", "args": [{"parameter": "label"}]}}
    )
    first = post(
        client,
        "computations",
        {"namespace": "tests", "shortKey": "lifecycle", "definition": definition},
        201,
    )
    g.grant(
        client, "computation", first["definition"], {"actions": ["revise_computation"]}
    )
    g.grant(
        client,
        "calculation",
        first["revision"],
        {"actions": ["call", "describe_calculation", "stop_calculation"]},
    )
    data = browser(db.settings, script="revision", ref=source, **first)
    assert data["used"]["outputs"][0]["rows"] == [
        {"display": "first", "label": "raw"},
        {"display": "second", "label": "raw"},
    ]
    second = data["second"]
    assert second["number"] == 2 and second["previous"] == first["revision"]
    g.grant(
        client, "calculation", second["revision"], {"actions": ["describe_calculation"]}
    )
    changed = get(client, "calculations/" + second["revision"])["body"]
    assert changed["parameters"][0]["key"] == "caption"
    output = changed["nodes"][0]["ports"][0]["outputs"][1]
    assert output == {
        "key": "label",
        "expr": {"op": "trim", "args": [{"parameter": "caption"}]},
    }
    previous = get(client, "calculations/" + first["revision"])
    assert previous["stopped"] and previous["body"]["parameters"][0]["key"] == "label"
    assert (
        get(client, "deliveries/" + data["used"]["deliveryRef"])["providedMembers"] == 2
    )


def test_result_only_workbench(client, db):
    result_journey(client, db, call_revision=True)


def test_selected_and_exclusive_outputs_workbench(client, db):
    source = str(g.load_batch(client))
    g.grant(client, "domain", None, {"actions": ["register_computation"]})
    g.grant(
        client,
        "submission",
        source,
        permissions() | {"recipient": "viewer"},
        token="viewer",
    )

    def register(key, definition, rules):
        revision = post(
            client,
            "computations",
            {"namespace": "tests", "shortKey": key, "definition": definition},
            201,
        )["revision"]
        g.grant(
            client,
            "calculation",
            revision,
            {"actions": ["call"], **rules},
            token="viewer",
        )
        return revision

    visible = computed("name")
    second = {"role": "otherSource"}
    visible["inputs"].append(second)
    visible["parameters"] = [
        {"key": "otherParameter", "spec": {"value": {"type": "text"}}}
    ]
    visible["nodes"].append(
        {
            "key": "companion",
            "source": second,
            "ports": [
                {
                    "key": "other",
                    "outputs": [
                        {"key": "display", "expr": ["name"]},
                        {"key": "title", "expr": {"parameter": "otherParameter"}},
                    ],
                }
            ],
        }
    )
    visible["outputs"].append(
        {
            "key": "otherOutput",
            "source": {"node": "companion", "port": "other"},
        }
    )
    revision = register("partial", visible, {"outputs": ["name"]})
    values = {"left": "undisclosed", "right": "permitted"}
    scalars = {
        "nodes": [
            {
                "key": "v",
                "ports": [
                    {"key": k, "expr": {"literal": v}} for k, v in values.items()
                ],
            }
        ],
        "outputs": [{"key": k, "source": {"node": "v", "port": k}} for k in values],
    }
    exclusive = register(
        "exclusive",
        scalars,
        {
            "exclusive": [
                {"output": k, "scopeKey": "together", "alternative": k} for k in values
            ]
        },
    )
    data = browser(
        db.settings,
        script="visibility",
        token="viewer",
        ref=source,
        visible=revision,
        exclusive=exclusive,
    )
    assert data["single"]["outputs"][0]["rows"] == [
        {"display": "first"},
        {"display": "second"},
    ]
    assert data["chosen"]["outputs"][0]["rows"] == [{"right": "permitted"}]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM service.delivery_input").fetchone() == (
            1,
        )
        assert tx.execute(
            "SELECT alternative FROM service.disclosure_scope"
        ).fetchall() == [("right",)]


def test_result_view_only_workbench(client, db):
    ref, _, _ = retain(client)
    fields = [["display"]]
    g.grant(
        client,
        "result",
        ref,
        {
            "actions": ["verify_result"],
            "read": fields,
            "describe": fields,
            "count": True,
            "positions": [0],
            "recipient": "viewer",
        },
        token="viewer",
    )
    response = browser(db.settings, script="view", token="viewer", ref=ref)
    assert response["limited"]["coverage"] == "partial"
    assert "members" not in response["limited"] and "rows" not in response["limited"]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (0,)


def result_journey(client, db, *, call_revision):
    ref = str(g.load_batch(client))
    g.grant(
        client,
        "domain",
        None,
        {"actions": ["register_computation", "evaluate", "retain"]},
    )
    g.grant(client, "submission", ref, permissions())
    request = request_for(ref, "name")
    request["outputs"] = [{"key": "name", "mode": "reference", "expiresAt": later()}]
    result = post(client, "evaluations", {"evaluation": request})["outputs"][0][
        "resultRef"
    ]
    fields = [["display"]]
    g.grant(
        client,
        "result",
        result,
        {
            "describe": fields,
            "read": fields,
            "project": fields,
            "disclose": fields,
            "recipient": "viewer",
            "positions": [1],
        },
        token="viewer",
    )
    revision = None
    if call_revision:
        revision = post(
            client,
            "computations",
            {
                "namespace": "views",
                "shortKey": "known",
                "definition": computed("display"),
            },
            201,
        )["revision"]
        g.grant(client, "calculation", revision, {"actions": ["call"]}, token="viewer")
    data = browser(
        db.settings, script="consumer", token="viewer", ref=result, revision=revision
    )
    for receipt in data.values():
        assert receipt["outputs"][0]["rows"] == [{"display": "second"}]
    assert len(data) == (3 if call_revision else 2)
    assert len({item["deliveryRef"] for item in data.values()}) == len(data)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT result_id::text, submission_id FROM service.delivery_input"
        ).fetchall() == [(result, None)] * len(data)
