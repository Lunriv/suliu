"""独立产物的读取、用途、身份和重绑定。"""

from datetime import UTC, datetime, timedelta

from . import test_governance as g
from .test_calculations import post, request_for
from .test_service import get, permissions

db = g.db
client = g.client


def later():
    return (datetime.now(UTC) + timedelta(hours=1)).isoformat()


def retain(client, *, count=False):
    ref = g.load_batch(client)
    g.grant(client, "domain", None, {"actions": ["evaluate", "retain"]})
    grant = g.grant(client, "submission", str(ref), permissions() | {"count": count})
    req = request_for(ref, "name")
    req["outputs"] = [{"key": "name", "mode": "reference", "expiresAt": later()}]
    info = post(client, "evaluations", {"evaluation": req})
    assert "deliveryRef" not in info and "rows" not in info["outputs"][0]
    assert ("members" in info["outputs"][0]) == count
    return info["outputs"][0]["resultRef"], grant, req


def test_retain_reload_bind_and_close(client, db):
    result, _grant, _ = retain(client)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
        assert tx.execute("SELECT member_count FROM computation.result").fetchone() == (
            2,
        )
        assert tx.execute(
            "SELECT dependencies FROM computation.production_input"
        ).fetchone() == ([["internal"], ["name"]],)
    assert get(client, "results/" + result)["state"] == "available"
    claim = {"kind": "result", "resultRef": result}
    first = post(client, "deliveries", claim)
    assert first["outputs"][0]["rows"] == [{"display": "first"}, {"display": "second"}]
    req = request_for(result, "display")
    req["inputs"][0]["target"]["kind"] = "result"
    again = post(client, "evaluations", {"evaluation": req})
    assert again["outputs"][0]["rows"] == first["outputs"][0]["rows"]
    assert get(client, "deliveries/" + first["deliveryRef"])["providedMembers"] == 2
    post(client, "results/" + result + "/closures", {"basis": "manual"})
    assert get(client, "results/" + result)["state"] == "closed"
    post(client, "deliveries", claim, 409)
    post(client, "evaluations", {"evaluation": req}, 409)
    assert get(client, "deliveries/" + first["deliveryRef"])["providedMembers"] == 2


def test_new_recipient_needs_result_permission_and_current_origin(client):
    result, grant, _ = retain(client)
    claim = {"kind": "result", "resultRef": result}
    post(client, "deliveries", claim, 404, token="viewer")
    paths = [["display"]]
    g.grant(
        client,
        "result",
        result,
        {
            "describe": paths,
            "read": paths,
            "project": paths,
            "disclose": paths,
            "recipient": "viewer",
            "positions": [1],
        },
        token="viewer",
    )
    info = get(client, "capabilities", resultRef=result, token="viewer")
    assert info["descriptor"]["coverage"] == "partial"
    assert {o["operation"] for o in info["operations"]} == {"query", "take_result"}
    assert info["operations"][0]["inputs"] == [claim]
    assert post(client, "queries", info["operations"][0]["inputs"][0], token="viewer")[
        "outputs"
    ][0]["rows"] == [{"display": "second"}]
    received = post(client, "deliveries", claim, token="viewer")["outputs"][0]
    assert received["rows"] == [{"display": "second"}]
    assert received["coverage"] == "partial" and received["members"] == 1
    g.change(client, grant["grant"], None)
    post(client, "deliveries", claim, 404, token="viewer")
    post(client, "deliveries", claim, 404)


def test_result_lookup_does_not_leak_population_across_member_scopes(client, db):
    ref, _, _ = retain(client, count=True)
    paths = [["display"]]
    g.grant(
        client,
        "result",
        ref,
        {
            "actions": ["verify_result"],
            "describe": paths,
            "count": True,
            "read": paths,
            "positions": [0],
            "recipient": "viewer",
        },
        token="viewer",
    )
    limited = get(client, "results/" + ref, token="viewer")
    assert limited["coverage"] == "partial" and "members" not in limited
    assert get(client, "results/" + ref)["members"] == 2
    claim = {"kind": "result", "resultRef": ref}
    for endpoint in ("queries", "deliveries"):
        denied = post(client, endpoint, claim, 403, token="viewer")
        assert "outputs" not in denied and "deliveryRef" not in denied
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
    assert post(client, "deliveries", claim)["outputs"][0]["members"] == 2


def test_closed_unshared_result_can_release_its_exact_physical_rows(client):
    from . import test_lifecycle as lifecycle
    from . import test_lineage as lineage

    ref, _, _ = retain(client)
    lineage.authorize(client)
    lifecycle.officer(client)
    (row,) = lifecycle.locate(client, ref, "result")["items"]
    assert row["present"] == [0, 1] and "selected" in row["holds"]
    lifecycle.dispose(client, row["representation"], "release", status=409)
    post(client, "results/" + ref + "/closures", {"basis": "done"})
    receipt = lifecycle.dispose(client, row["representation"], "release")
    assert receipt["positions"] == [0, 1]
    (row,) = lifecycle.locate(client, ref, "result")["items"]
    assert (
        row["positions"] == [0, 1] and not row["present"] and "released" in row["holds"]
    )
    assert get(client, "results/" + ref)["state"] == "closed"


def test_withdrawn_result_locates_only_affected_physical_rows(client):
    from . import test_lifecycle as lifecycle
    from . import test_lineage as lineage

    ref, _, _ = retain(client)
    lineage.authorize(client)
    lifecycle.officer(client)
    order = lineage.stop(client, ref, {"position": 1}, kind="result")
    (row,) = lifecycle.copies(client, order)["items"]
    assert row["positions"] == [1] and row["nextAction"] == "isolate"
    lifecycle.dispose(client, row["representation"], "isolate", order)
    lifecycle.dispose(client, row["representation"], "erase", order)
    assert lifecycle.locate(client, ref, "result")["items"][0]["present"] == [0]


def test_full_reuse_reads_saved_values_only_and_does_not_refresh_expiry(
    client, db, monkeypatch
):
    from suliu import storage
    from suliu.computation import engine

    result, _, req = retain(client)
    original = storage.open_read

    def observe(tx, source, *args, **kw):
        assert isinstance(source, storage.ProducedSlice)
        return original(tx, source, *args, **kw)

    def no_recalculation(*args, **kw):
        raise AssertionError("unexpected recalculation")

    monkeypatch.setattr(storage, "open_read", observe)
    monkeypatch.setattr(engine, "execute", no_recalculation)
    req["outputs"] = [{"key": "name", "reuse": result}]
    checked = post(client, "evaluations", {"evaluation": req})
    (port,) = checked["outputs"]
    assert port["reused"] and port["rows"] == [
        {"display": "first"},
        {"display": "second"},
    ]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT result_id::text,submission_id FROM service.delivery_input"
        ).fetchone() == (result, None)
        assert tx.execute("SELECT count(*) FROM computation.production").fetchone() == (
            1,
        )
    req["outputs"][0]["mode"] = "reference"
    assert (
        post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]
        == result
    )
    req["definition"]["nodes"][0]["ports"][0]["limit"] = 20
    assert (
        post(client, "evaluations", {"evaluation": req}, 409)["reason"]
        == "reuse_mismatch"
    )
    post(client, "results/" + result + "/closures", {"basis": "manual"})
    post(client, "evaluations", {"evaluation": req}, 409)


def test_same_values_are_not_an_equivalence_proof_and_recompute_is_explicit(
    client, db, monkeypatch
):
    from copy import deepcopy

    from suliu.computation import engine

    from .test_evaluation_engine import NUM

    source = g.setup_source(
        client, descriptor={"ordered": True, "grain": "entry", "fields": {"v": NUM}}
    )
    rights = {
        "recipient": "user",
        "describe": [["v"]],
        "read": [["v"]],
        "expression": [["v"]],
        "disclose": [["v"]],
    }

    def batch():
        ref = g.submit(client, source, [{"v": "1.000"}], g.A, count=1)["submission"]
        return ref, g.grant(client, "submission", ref, rights)["grant"]

    one, grant = batch()
    two, _ = batch()
    assert one != two
    g.grant(client, "domain", None, {"actions": ["evaluate", "retain"]})
    req = request_for(one, "v")
    req["definition"]["parameters"] = [{"key": "delta", "spec": NUM}]
    req["parameters"] = {"delta": "0.000"}
    req["definition"]["nodes"][0]["ports"][0]["outputs"][0]["expr"] = {
        "op": "add",
        "args": [["v"], {"parameter": "delta"}],
    }
    req["outputs"] = [{"key": "v", "mode": "reference", "expiresAt": later()}]
    result = post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]
    req["outputs"] = [{"key": "v", "reuse": result}]
    calls = []
    original = engine.execute

    def measured(*args, **kw):
        calls.append(1)
        return original(*args, **kw)

    monkeypatch.setattr(engine, "execute", measured)
    reused = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    assert reused["reused"] and reused["rows"] == [{"display": "1.000"}]
    literal = deepcopy(req)
    literal["definition"]["nodes"][0]["ports"][0]["outputs"][0]["expr"]["args"][1] = {
        "literal": "0.000"
    }
    precision = deepcopy(req)
    precision["definition"]["parameters"][0]["spec"]["value"]["precision"] += 1
    other = deepcopy(req)
    other["inputs"][0]["target"]["ref"] = two
    for changed in (
        req | {"parameters": {"delta": "0.010"}},
        literal,
        precision,
        other,
        req
        | {
            "consistency": {
                "mode": "bounded",
                "maxAgeSeconds": 3600,
                "maxSkewSeconds": 0,
            }
        },
    ):
        assert (
            post(client, "evaluations", {"evaluation": changed}, 409)["reason"]
            == "reuse_mismatch"
        )
    g.change(client, grant, None)
    g.grant(client, "submission", one, rights | {"positions": [0]})
    assert (
        post(client, "evaluations", {"evaluation": req}, 409)["reason"]
        == "reuse_mismatch"
    )
    assert not calls
    req["outputs"] = [{"key": "v"}]
    independently = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    assert independently["rows"] == reused["rows"] and not independently["reused"]
    assert calls == [1]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (2,)


def test_new_call_scope_cannot_inherit_an_old_unrestricted_result(client):
    ref = g.load_batch(client)
    g.grant(client, "domain", None, {"actions": ["register_computation", "retain"]})
    g.grant(client, "submission", str(ref), permissions())
    req = request_for(ref, "name")
    rev = post(
        client,
        "computations",
        {"namespace": "c", "shortKey": "x", "definition": req.pop("definition")},
        201,
    )["revision"]
    req["revision"] = rev
    grant = g.grant(client, "calculation", rev, {"actions": ["call"]})["grant"]
    req["outputs"] = [{"key": "name", "mode": "reference", "expiresAt": later()}]
    result = post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]
    g.change(client, grant, None)
    g.grant(
        client,
        "calculation",
        rev,
        {
            "actions": ["call"],
            "exclusive": [
                {"output": "name", "scopeKey": "policy", "alternative": "part"}
            ],
        },
    )
    post(client, "deliveries", {"kind": "result", "resultRef": result}, 404)
    req["outputs"] = [{"key": "name", "reuse": result}]
    assert (
        post(client, "evaluations", {"evaluation": req}, 409)["reason"]
        == "reuse_mismatch"
    )
    req["outputs"] = [{"key": "name"}]
    assert (
        post(client, "evaluations", {"evaluation": req})["outputs"][0]["members"] == 2
    )


def test_expiry_stops_claim_rebinding_and_exact_reuse_without_erasing_old_delivery(
    client, db
):
    ref = g.load_batch(client)
    g.grant(client, "domain", None, {"actions": ["evaluate", "retain"]})
    g.grant(client, "submission", str(ref), permissions())
    req = request_for(ref, "name")
    with db.transaction() as tx:
        end = tx.execute("SELECT clock_timestamp() + interval '2 seconds'").fetchone()[
            0
        ]
    req["outputs"] = [
        {"key": "name", "mode": "reference", "expiresAt": end.isoformat()}
    ]
    result = post(client, "evaluations", {"evaluation": req})["outputs"][0]["resultRef"]
    claim = {"kind": "result", "resultRef": result}
    receipt = post(client, "deliveries", claim)["deliveryRef"]
    with db.transaction() as tx:
        tx.execute("SELECT pg_sleep_until(%s)", (end,))
    assert get(client, "results/" + result)["state"] == "expired"
    post(client, "deliveries", claim, 409)
    post(client, "queries", claim, 409)
    req["outputs"] = [{"key": "name", "reuse": result}]
    post(client, "evaluations", {"evaluation": req}, 409)
    next_req = request_for(result, "display")
    next_req["inputs"][0]["target"]["kind"] = "result"
    post(client, "evaluations", {"evaluation": next_req}, 409)
    assert get(client, "deliveries/" + receipt)["providedMembers"] == 2


def test_retention_does_not_grant_population_or_count_on_rebinding(client):
    ref, _, original = retain(client)
    info = get(client, "results/" + ref)
    assert "members" not in info and not info.get("evidence")
    desc = get(client, "capabilities", resultRef=ref)
    assert not desc["calculationInput"]["count"]
    original["outputs"] = [{"key": "name", "mode": "reference", "reuse": ref}]
    kept = post(client, "evaluations", {"evaluation": original})["outputs"][0]
    assert kept["resultRef"] == ref and "members" not in kept
    req = request_for(ref, "display")
    req["inputs"][0]["target"]["kind"] = "result"
    row = post(client, "evaluations", {"evaluation": req})["outputs"][0]
    assert row["members"] == len(row["rows"]) == 2 and not row.get("evidence")
    spec = req["definition"]
    spec["nodes"] = [
        {
            "key": "summary",
            "source": spec["inputs"][0],
            "port": "total",
            "scalar": True,
            "measures": [{"op": "count", "key": "n"}],
        }
    ]
    spec["outputs"][0]["source"] = {"node": "summary", "port": "total"}
    post(client, "evaluations", {"evaluation": req}, 403)
