"""从公开调用验证同一执行中输入、输出、交接与互斥范围的对应。"""

from . import test_governance as g
from .test_service import AUTH, USE, get, permissions

db = g.db
client = g.client

SLOT = {"role": "src"}


def computed(*fields):
    return {
        "inputs": [SLOT],
        "nodes": [
            {
                "key": "project",
                "source": SLOT,
                "ports": [
                    {"key": name, "outputs": [{"key": "display", "expr": [name]}]}
                    for name in fields
                ],
            }
        ],
        "outputs": [
            {"key": k, "source": {"node": "project", "port": k}} for k in fields
        ],
    }


def request_for(ref, *fields):
    return {
        "definition": computed(*fields),
        "inputs": [
            {"source": SLOT, "target": {"kind": "source_slice", "ref": str(ref)}}
        ],
        "outputs": [{"key": k} for k in fields],
    }


def post(client, path, body, status=200, token="user"):
    result = client.post(
        "/api/v1/" + path,
        headers=AUTH | {"Authorization": "Bearer " + token},
        json=USE | body,
    )
    assert result.status_code == status, result.text
    return result.json()


def test_sibling_projection_does_not_replace_permission_to_count_members(client):
    ref = g.load_batch(client)
    g.grant(client, "domain", None, {"actions": ["evaluate"]})
    g.grant(client, "submission", str(ref), permissions())
    req = request_for(ref, "name")
    req["definition"]["nodes"].append(
        {
            "key": "summary",
            "port": "total",
            "source": SLOT,
            "scalar": True,
            "measures": [{"op": "count", "key": "n"}],
        }
    )
    req["definition"]["outputs"].append(
        {"key": "amount", "source": {"node": "summary", "port": "total"}}
    )
    assert (
        post(client, "evaluations", {"evaluation": req})["outputs"][0]["key"] == "name"
    )
    req["outputs"].append({"key": "amount"})
    post(client, "evaluations", {"evaluation": req}, 403)
    req["outputs"].pop(0)
    post(client, "evaluations", {"evaluation": req}, 403)


def test_count_permission_follows_projected_members_and_controls_statistics(client):
    ref = g.load_batch(client)
    g.grant(client, "domain", None, {"actions": ["evaluate"]})
    grant = g.grant(
        client, "submission", str(ref), permissions() | {"expression": [["name"]]}
    )
    req = request_for(ref, "name")
    summary = {
        "key": "amount",
        "source": {"node": "project", "port": "name"},
        "port": "out",
        "measures": [{"op": "count", "key": "number"}],
    }
    req["definition"]["nodes"].append(summary)
    req["definition"]["outputs"].append(
        {"key": "sum", "source": {"node": "amount", "port": "out"}}
    )
    short = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    assert short["members"] == 2 and not short.get("evidence")
    req["outputs"] = [{"key": "sum"}]
    post(client, "evaluations", {"evaluation": req}, 403)
    summary["source"] = SLOT
    summary["measures"][0]["path"] = ["name"]
    post(client, "evaluations", {"evaluation": req}, 403)
    summary["measures"][0]["op"] = "count_distinct"
    post(client, "evaluations", {"evaluation": req}, 403)
    g.change(client, grant["grant"], None)
    g.grant(
        client,
        "submission",
        str(ref),
        permissions() | {"expression": [["name"]], "count": True},
    )
    valid = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    assert valid["rows"] == [{"number": "2"}] and valid["evidence"]["population"] == 2


def test_read_known_and_limited_fields(client, db):
    ref = g.load_batch(client)
    g.grant(client, "domain", None, {"actions": ["evaluate"]})
    g.grant(client, "submission", str(ref), permissions())
    req = request_for(ref, "name", "flag")
    post(client, "evaluations", {"evaluation": req}, 403)
    req["outputs"] = [{"key": "name", "limit": 1}]
    response = post(client, "queries", {"kind": "calculation", "evaluation": req})
    (port,) = response["outputs"]
    assert port["rows"] == [{"display": "first"}]
    assert port["resolvedInputs"][0]["paths"] == [["name"]]
    assert port["coverage"] == "partial" and port["truncated"]
    assert "internal" not in str(response)
    evidence = get(client, "deliveries/" + response["deliveryRef"])
    assert evidence["providedMembers"] == 1
    assert evidence["provided"][0]["key"] == "name"
    assert evidence["evidence"] == "L0"
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT dependencies FROM service.output_input"
        ).fetchall() == [([["internal"], ["name"]],)]
    req["definition"]["nodes"][0]["ports"][0]["predicate"] = {
        "op": "eq",
        "args": [["flag"], {"literal": "yes"}],
    }
    req["outputs"] = [{"key": "name"}]
    filtered = post(client, "evaluations", {"evaluation": req})
    assert filtered["outputs"][0]["rows"] == [{"display": "second"}]


def test_named_public_contract_and_stop(client, db):
    ref = g.load_batch(client)
    g.grant(client, "domain", None, {"actions": ["register_computation"]})
    g.grant(client, "submission", str(ref), permissions())
    req = request_for(ref, "name", "flag")
    receipt = post(
        client,
        "computations",
        {"namespace": "N", "shortKey": "x", "definition": req.pop("definition")},
        201,
    )
    req["revision"] = rev = receipt["revision"]
    g.grant(
        client,
        "calculation",
        rev,
        {"actions": ["call", "stop_calculation"], "outputs": ["name"]},
    )
    described = get(client, f"calculations/{rev}/outputs")
    assert [o["key"] for o in described["outputs"]] == ["name"]
    post(client, "evaluations", {"evaluation": req}, 403)
    req["outputs"] = [{"key": "name"}]
    result = post(client, "evaluations", {"evaluation": req})
    assert result["revision"] == rev and result["outputs"][0]["members"] == 2
    post(
        client,
        f"computations/{receipt['definition']}/stops",
        {"basis": "stop", "expectedRevision": rev},
    )
    post(client, "evaluations", {"evaluation": req}, 409)
    assert get(client, "deliveries/" + result["deliveryRef"])["providedMembers"] == 2


def test_constant_ports_and_disclosure_groups(client, db):
    g.grant(client, "domain", None, {"actions": ["register_computation", "evaluate"]})
    keys = ("left", "right")
    body = {
        "nodes": [
            {
                "key": "v",
                "ports": [
                    {"key": key, "expr": {"literal": str(n)}}
                    for n, key in enumerate(keys)
                ],
            }
        ],
        "outputs": [{"key": key, "source": {"node": "v", "port": key}} for key in keys],
    }
    rev = post(
        client,
        "computations",
        {"namespace": "N", "shortKey": "C", "definition": body},
        201,
    )["revision"]
    g.grant(
        client,
        "calculation",
        rev,
        {
            "actions": ["call"],
            "exclusive": [
                {"output": key, "scopeKey": "pair", "alternative": key} for key in keys
            ],
        },
    )
    req = {"revision": rev, "outputs": [{"key": key} for key in keys]}
    post(client, "evaluations", {"evaluation": req}, 403)
    req["outputs"] = [{"key": "right"}]
    result = post(client, "evaluations", {"evaluation": req})
    assert result["outputs"][0]["rows"] == [{"right": "1"}]
    assert get(client, "deliveries/" + result["deliveryRef"])["providedMembers"] == 1
    req["outputs"] = [{"key": "left"}]
    post(client, "evaluations", {"evaluation": req}, 403)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.delivery_input").fetchone() == (
            0,
        )
        assert tx.execute(
            "SELECT alternative FROM service.disclosure_scope"
        ).fetchall() == [("right",)]


def test_named_revision_has_current_head_but_calls_and_history_pin_their_own_version(
    client, db
):
    ref = g.load_batch(client)
    g.grant(client, "domain", None, {"actions": ["register_computation"]})
    g.grant(client, "submission", str(ref), permissions() | {"count": True})
    req = request_for(ref, "name")
    original = req.pop("definition")
    created = post(
        client,
        "computations",
        {"namespace": "scope", "shortKey": "fixed", "definition": original},
        201,
    )
    first = created["revision"]
    stable = created["definition"]
    endpoint = f"computations/{stable}/revisions"
    g.grant(client, "computation", stable, {"actions": ["revise_computation"]})
    g.grant(client, "calculation", first, {"actions": ["call", "stop_calculation"]})
    g.grant(
        client,
        "calculation",
        first,
        {"actions": ["describe_calculation"]},
        token="viewer",
    )
    assert (
        post(
            client, endpoint, {"expectedRevision": first, "definition": original}, 409
        )["reason"]
        == "unchanged_version"
    )
    updated = computed("name")
    updated["parameters"] = [{"key": "constant", "spec": {"value": {"type": "text"}}}]
    updated["nodes"] += [
        {
            "key": "full",
            "source": SLOT,
            "port": "n",
            "measures": [{"op": "count", "key": "size"}],
        },
        {
            "key": "source",
            "ports": [{"key": "item", "expr": {"parameter": "constant"}}],
        },
    ]
    updated["outputs"] += [
        {"key": "label", "source": {"node": "source", "port": "item"}},
        {"key": "amount", "source": {"node": "full", "port": "n"}},
    ]
    command = {"expectedRevision": first, "definition": updated}
    current = post(client, endpoint, command, 201)
    assert (
        current["definition"] == stable
        and current["previous"] == first
        and current["number"] == 2
    )
    assert post(client, endpoint, command, 409)["reason"] == "revision_conflict"
    latest = current["revision"]
    g.grant(client, "calculation", latest, {"actions": ["call"]})
    get(client, f"calculations/{latest}", status=404)
    items = get(client, f"calculations/{latest}/outputs")["outputs"]
    assert {i["key"]: (i["shape"], i["fields"]) for i in items} == {
        "label": ("scalar", ["item"]),
        "name": ("collection", ["display"]),
        "amount": ("record", ["size"]),
    }
    label = next(i for i in items if i["key"] == "label")
    assert label["inputs"] == [] and label["parameters"][0]["key"] == "constant"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
    for text in ("blue", "green"):
        reply = post(
            client,
            "evaluations",
            {
                "evaluation": {
                    "revision": latest,
                    "outputs": [{"key": "label"}],
                    "parameters": {"constant": text},
                }
            },
        )
        assert reply["outputs"][0]["rows"] == [{"item": text}]
    before = post(client, "evaluations", {"evaluation": req | {"revision": first}})
    post(
        client,
        f"computations/{stable}/stops",
        {"expectedRevision": first, "basis": "retired"},
    )
    post(client, "evaluations", {"evaluation": req | {"revision": first}}, 409)
    assert get(client, f"calculations/{first}", token="viewer")["stopped"]
    after = post(client, "evaluations", {"evaluation": req | {"revision": latest}})
    assert before["outputs"] == after["outputs"]
    assert get(client, "deliveries/" + before["deliveryRef"])["providedMembers"] == 2
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM computation.revision").fetchone() == (
            2,
        )
