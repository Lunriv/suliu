"""已采用端可作为普通受管输入。版本归属、物理表示、质量与实际生产分别核实。"""

from copy import deepcopy
from uuid import uuid4

from . import test_adoption as a
from . import test_governance as g
from .test_calculations import post
from .test_managed import request
from .test_runtime_maintenance import authorize, maintain, source
from .test_service import get, query

base_db = a.base_db
db = a.db
client = g.client
FIELDS = [["v"]]


def viewer(client, kind, ref):
    return g.grant(
        client,
        kind,
        ref,
        {
            "actions": ["list", "verify_delivery"],
            "read": FIELDS,
            "project": FIELDS,
            "disclose": FIELDS,
            "describe": FIELDS,
            "recipient": "viewer",
        },
        token="viewer",
    )


def scenario(client, db, values=(" a ", " b "), rules=None):
    binding, model = a.setup(client, db)
    target = a.create(client, model, rules=rules)
    submitted, grant = source(client, binding, target[0], values)
    req = maintain(("port", submitted, target, None))["evaluation"]
    req["definition"]["nodes"][0]["ports"][0]["outputs"][0]["expr"] = {
        "op": "trim",
        "args": [["v"]],
    }
    return req, model, grant


def permit_transform(client, db):
    authorize(client, db)
    with db.transaction() as tx:
        ref, permissions = tx.execute(
            "SELECT submission_id,permissions FROM governance.grant_record WHERE subject='user' AND submission_id IS NOT NULL"
        ).fetchone()
        old = tx.execute(
            "SELECT id FROM governance.grant_record WHERE submission_id=%s", (ref,)
        ).fetchone()[0]
    g.change(client, str(old), None)
    return g.grant(
        client, "submission", str(ref), permissions | {"expression": FIELDS}
    )["grant"]


def test_clean_then_adopt_controlled_read_and_revocation(client, db):
    req, _model, _ = scenario(
        client, db, rules={"quality": {"purpose": "use", "expected": 2}}
    )
    grant = permit_transform(client, db)
    result = post(client, "evaluations", {"evaluation": req})
    assert "deliveryRef" not in result
    (port,) = result["outputs"]
    assert "rows" not in port and port["judgment"]
    target = req["outputs"][0]["adopt"]["dataset"]
    viewer(client, "dataset", target)
    viewer(client, "content", port["content"])
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.source_part").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (0,)
        assert tx.execute(
            "SELECT output_key FROM computation.production WHERE content_id=%s",
            (port["content"],),
        ).fetchall() == [("port",)]
        assert tx.execute(
            "SELECT observation->'total' FROM governance.judgment WHERE content_id=%s",
            (port["content"],),
        ).fetchone() == (2,)
    current = request(client, target)
    fixed = request(client, port["content"], "content")
    for spec in (current, fixed):
        delivered = query(client, spec, token="viewer")
        assert delivered["result"] == [{"out": "a"}, {"out": "b"}]
    post(client, "evaluations", {"evaluation": req}, 409)
    g.change(client, grant, None)
    for spec in (current, fixed):
        query(client, spec, status=404, token="viewer")
    assert (
        get(client, "deliveries/" + delivered["deliveryRef"], token="viewer")[
            "providedMembers"
        ]
        == 2
    )


def test_adoption_can_be_checked_after_interruption_without_replaying_it(
    client, db, monkeypatch
):
    import pytest
    from starlette.responses import JSONResponse

    req, _, _ = scenario(client, db)
    permit_transform(client, db)
    req["definition"]["outputs"].append(
        {"key": "preview", "source": req["definition"]["outputs"][0]["source"]}
    )
    req["outputs"].append({"key": "preview"})
    target = req["outputs"][0]["adopt"]
    path = f"datasets/{target['dataset']}/adoptions"
    args = {"requirement": target["requirement"], "output": "port"}
    get(client, path, status=404, **args)
    headers = []

    async def cut(response, scope, receive, send):
        headers.append(response.headers["X-Delivery-Ref"])
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": response.raw_headers,
            }
        )
        raise ConnectionError("interrupted")

    with monkeypatch.context() as patch, pytest.raises(ConnectionError):
        patch.setattr(JSONResponse, "__call__", cut)
        post(client, "evaluations", {"evaluation": req})
    original = get(client, path, scope="batch", **args)
    assert original["content"] and original["selection"] and original["decision"]
    assert "rows" not in original and "members" not in original
    assert get(client, path, requestRef=original["requestRef"], **args) == original
    for change in (
        {"previous": original["selection"]},
        {"output": "preview"},
        {"purpose": "other"},
        {"requestRef": "other"},
        {"requirement": str(uuid4())},
        {"token": "viewer"},
    ):
        get(client, path, status=404, **(args | change))
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM computation.production").fetchone() == (
            1,
        )
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (0,)
    target["previous"] = original["selection"]
    successor = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    assert (
        get(client, path, previous=original["selection"], **args)["selection"]
        == successor["selection"]
    )
    assert get(client, path, **args) == original


def test_multi_port_joint_adoption_and_stale_predecessor(client, db):
    req, model, _ = scenario(client, db)
    target2, candidate2 = a.create(client, model, key="y")
    permit_transform(client, db)
    spec = req["definition"]
    spec["outputs"].append({"key": "other", "source": spec["outputs"][0]["source"]})
    req["outputs"].append(
        {
            "key": "other",
            "mode": "adopt",
            "adopt": {
                "dataset": target2,
                "requirement": candidate2["requirement"],
                "previous": str(uuid4()),
            },
        }
    )
    failed = post(client, "evaluations", {"evaluation": req}, 409)
    assert failed["reason"] == "selection_conflict"
    with db.transaction() as tx:
        for table in ("storage.adoption", "storage.revision", "computation.production"):
            assert tx.execute("SELECT count(*) FROM " + table).fetchone() == (0,)
    independent = post(
        client, "evaluations", {"evaluation": req | {"independent": True}}
    )
    assert [p["key"] for p in independent["outputs"]] == ["port"]
    assert independent["failures"] == [{"key": "other", "reason": "selection_conflict"}]


def test_quality_rejection_and_requirement_change(client, db):
    req, _model, _ = scenario(
        client, db, rules={"quality": {"purpose": "use", "expected": 3}}
    )
    permit_transform(client, db)
    stale = deepcopy(req)
    stale["outputs"][0]["adopt"]["requirement"] = str(uuid4())
    assert (
        post(client, "evaluations", {"evaluation": stale}, 409)["reason"]
        == "requirement_conflict"
    )
    assert (
        post(client, "evaluations", {"evaluation": req}, 409)["reason"]
        == "control_count_mismatch"
    )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone() == (0,)


def test_disclose_retain_and_adopt_have_separate_effects_in_one_evaluation(client, db):
    from .test_materializations import later

    req, _, _ = scenario(client, db)
    permit_transform(client, db)
    graph = req["definition"]
    for key in ("preview", "held"):
        graph["outputs"].append({"key": key, "source": graph["outputs"][0]["source"]})
    req["outputs"].extend(
        [{"key": "preview"}, {"key": "held", "mode": "reference", "expiresAt": later()}]
    )
    reply = post(client, "evaluations", {"evaluation": req})
    adopted, preview, held = reply["outputs"]
    assert adopted["content"] and "resultRef" not in adopted and "rows" not in adopted
    assert preview["rows"] == [{"v": "a"}, {"v": "b"}] and "resultRef" not in preview
    assert held["resultRef"] and "rows" not in held and "content" not in held
    ref = reply["deliveryRef"]
    assert [p["key"] for p in get(client, "deliveries/" + ref)["provided"]] == [
        "preview"
    ]
    with db.transaction() as tx:
        assert tx.execute("SELECT output_key FROM service.output_scope").fetchall() == [
            ("preview",)
        ]
        assert tx.execute(
            "SELECT output_key FROM computation.production ORDER BY output_key"
        ).fetchall() == [("held",), ("port",)]
    post(client, "deliveries", {"kind": "result", "resultRef": ref}, 404)
    assert (
        post(client, "deliveries", {"kind": "result", "resultRef": held["resultRef"]})[
            "outputs"
        ][0]["rows"]
        == preview["rows"]
    )
