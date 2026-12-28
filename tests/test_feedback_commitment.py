"""交接前约定回传，按原接收端、原契约与实发范围分别核实。"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from suliu import feedback
from suliu.api import create_app
from suliu.service_api import service_routes

from . import test_feedback as f
from . import test_feedback_exchange as exchange
from . import test_files as files
from . import test_governance as g
from . import test_runtime as tasks
from . import test_supply as supply
from .test_service import get, known, permissions, query, service_app

base_db = exchange.base_db
db = exchange.db
client = g.client


def origin(api, *, verify=True):
    submission = str(g.load_batch(api))
    rights = permissions()
    rights["actions"] = ["export", "verify_delivery"] if verify else ["export"]
    reader = g.grant(api, "submission", submission, rights)["grant"]
    source = f.proof_source(api)
    domain = g.grant(
        api, "domain", None, {"actions": ["review_feedback", "submit_feedback"]}
    )["grant"]
    body = known(submission, ("name",))
    return body, source, domain, reader


def contract(db, delivery):
    with db.transaction() as tx:
        row = tx.execute(
            """SELECT c.versions,c.members,c.level,
                      a.request_ref=issued.request_ref,a.happened_at<=h.sending_at
               FROM service.feedback_contract c JOIN service.handoff h ON h.id=c.delivery_id
               JOIN governance.audit a ON a.id=c.decision_id
               JOIN governance.audit issued ON issued.id=h.disclosure_id
               WHERE h.id=%s""",
            (delivery,),
        ).fetchone()
        assert row and row[3:] == (True, True)
        return row[:3]


def test_ordinary_feedback_contract_is_part_of_the_first_handoff(client, db):
    body, source, role, _ = origin(client)
    bare = query(client, body)
    assert "feedback" not in get(client, "deliveries/" + bare["deliveryRef"])
    terms = f.terms(source, "L1")
    for invalid, code in [
        (terms | {"binding": terms["binding"] + 1}, 409),
        (terms | {"path": ["proof", "kind"]}, 422),
        (terms | {"level": "L4"}, 422),
    ]:
        query(client, body | {"feedback": invalid}, status=code)
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT (SELECT count(*) FROM service.handoff),
                      (SELECT count(*) FROM service.feedback_contract)"""
        ).fetchone() == (1, 0)
    result = query(client, body | {"feedback": terms})
    issued = result["deliveryRef"]
    path = "deliveries/" + issued
    assert result["result"] == bare["result"]
    target = body["inputs"][0]["target"]["ref"]
    assert contract(db, issued) == ([UUID(target)], 2, "L1")
    assert get(client, path)["feedback"] == {
        "commitment": "L1",
        "verified": ["L0"],
        "missing": ["L1"],
    }
    f.put(client, path + "/feedback", {"terms": f.terms(source, "L2")}, status=409)
    (receipt,), _ = f.stage(
        client,
        source,
        [f.observation({"deliveryRef": issued, "versions": [target], "members": 2})],
    )
    assert f.verify(client, receipt)["feedback"]["missing"] == []
    g.change(client, role, {"actions": ["submit_feedback"]})
    assert "feedback" not in get(client, path)
    query(client, body | {"feedback": terms}, status=404)
    assert query(client, body)["result"] == bare["result"]


def test_only_agreed_outcome_window_restricts_observation_and_allows_late_proof(
    client, db
):
    body, source, _, _ = origin(client)
    before = datetime.now(UTC)
    limits = {
        "windowStart": before.isoformat(),
        "windowEnd": (before + timedelta(days=1)).isoformat(),
    }
    for invalid in [
        f.terms(source) | {"windowStart": limits["windowStart"]},
        f.terms(source) | limits | {"windowEnd": limits["windowStart"]},
        f.terms(source, "L2") | limits,
    ]:
        query(client, body | {"feedback": invalid}, status=422)
    pre = query(client, body | {"feedback": f.terms(source) | limits})["deliveryRef"]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT window_start,window_end FROM service.feedback_contract WHERE delivery_id=%s",
            (pre,),
        ).fetchone() == (before, before + timedelta(days=1))

    ref = query(client, body)["deliveryRef"]
    path = "deliveries/" + ref
    detail = get(client, path)
    observed = datetime.now(UTC)
    end = observed + timedelta(microseconds=1)
    terms = f.terms(source) | {
        "windowStart": observed.isoformat(),
        "windowEnd": end.isoformat(),
    }
    agreement = f.put(client, path + "/feedback", {"terms": terms}, status=201)
    usage = f.observation(agreement, "use", observedAt=detail["confirmedAt"])
    (used,), _ = f.stage(client, source, [usage])
    f.verify(client, used)
    result = f.observation(
        agreement,
        "outcome",
        useRef=used,
        result="negative",
        windowStart=observed.isoformat(),
        windowEnd=end.isoformat(),
    )
    assert datetime.fromisoformat(result["observedAt"]) > end
    early, late, valid = [
        result | {"windowStart": detail["confirmedAt"]},
        result | {"windowEnd": result["observedAt"]},
        result,
    ]
    refs, _ = f.stage(client, source, [early, late, valid])
    for material in refs[:2]:
        assert (
            f.verify(client, material, status=409)["reason"] == "outside_agreed_window"
        )
        assert get(client, "materials/" + material)["status"] == "pending"
    assert f.verify(client, refs[2])["feedback"]["verified"] == ["L0", "L2", "L3"]


def test_feedback_cannot_infer_the_right_to_verify_the_original(client, db):
    body, source, _, _ = origin(client, verify=False)
    query(client, body | {"feedback": f.terms(source)}, status=404)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
    assert query(client, body)["result"]


def test_contract_cannot_point_at_unrelated_object_fields(client, db):
    main = g.setup_source(client)
    source = f.proof_source(client)
    g.grant(client, "domain", None, {"actions": [*tasks.RIGHTS, "review_feedback"]})
    eval_body = {"evaluation": tasks.scheduled("v")["evaluation"]}
    for path in (["object"], ["array"]):
        terms = f.terms(main, "L1") | {"path": path}
        result = f.put(
            client, "evaluations", eval_body | {"feedback": terms}, status=422
        )
        assert result["reason"] == "invalid_material"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
    assert f.put(
        client, "evaluations", eval_body | {"feedback": f.terms(source, "L1")}
    )["deliveryRef"]


def test_complete_empty_delivery_requires_an_independent_receipt(client, db):
    body, source, _, _ = origin(client)
    submitted = body["inputs"][0]["target"]["ref"]
    body.update(
        feedback=f.terms(source, "L1"), filter={"path": ["flag"], "value": "none"}
    )
    issued = query(client, body)
    assert issued["result"] == []
    ref = issued["deliveryRef"]
    assert contract(db, ref) == ([UUID(submitted)], 0, "L1")
    assert get(client, "deliveries/" + ref)["feedback"]["missing"] == ["L1"]
    (receipt,), _ = f.stage(
        client,
        source,
        [f.observation({"deliveryRef": ref, "versions": [submitted], "members": 0})],
    )
    assert f.verify(client, receipt)["feedback"]["missing"] == []


def rebind(api, source):
    key = source["source"]
    g.grant(
        api, "source", key, {"actions": ["rebind"]}, token="owner", purpose="register"
    )
    result = g.post(
        api,
        f"sources/{key}/bindings",
        {
            "expectedRevision": source["bindingRevision"],
            "contractRevision": source["contractRevision"],
        },
        status=201,
    )
    assert result["bindingRevision"] == source["bindingRevision"] + 1


def test_subscription_does_not_silently_keep_a_replaced_feedback_binding(client, db):
    *_, first, source, path = exchange.prepare(client, db)
    rebind(client, source)
    result = exchange.snapshot(client, path, first["selection"], status=409)
    assert result["reason"] == "binding_conflict"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)


def test_predeclared_terms_require_actual_inline_handoff_and_use_delivery_as_version(
    client, db
):
    g.setup_source(client)
    source = f.proof_source(client)
    g.grant(
        client,
        "domain",
        None,
        {"actions": [*tasks.RIGHTS, "review_feedback", "submit_feedback"]},
    )
    terms = f.terms(source, "L1")
    intent = tasks.scheduled("x")
    f.put(client, "tasks", intent | {"feedback": terms}, status=422)
    calc = intent["evaluation"]
    ref_only = calc | {
        "outputs": [{"key": "x", "mode": "reference", "expiresAt": tasks.expiry()}]
    }
    f.put(
        client, "evaluations", {"evaluation": ref_only, "feedback": terms}, status=422
    )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM computation.result").fetchone() == (0,)
    saved = f.put(client, "evaluations", {"evaluation": ref_only})["outputs"][0][
        "resultRef"
    ]
    target = {"kind": "result", "resultRef": saved}
    for path, data in [
        ("queries", {"kind": "calculation", "evaluation": calc}),
        ("evaluations", {"evaluation": calc}),
        ("deliveries", target),
        ("queries", target),
    ]:
        result = f.put(client, path, data | {"feedback": terms})
        issued = result["deliveryRef"]
        assert issued != saved
        assert contract(db, issued) == ([UUID(issued)], 1, "L1")
        assert get(client, "deliveries/" + issued)["feedback"]["missing"] == ["L1"]
    (receipt,), _ = f.stage(
        client,
        source,
        [f.observation({"deliveryRef": issued, "versions": [issued], "members": 1})],
    )
    assert f.verify(client, receipt)["feedback"]["verified"] == ["L0", "L1"]


def test_supply_uses_the_selected_release_contract_on_every_handoff(client, db):
    _, _, target, _, one, _ = supply.setup(client, db)
    first = supply.publish(client, target, one["content"])
    source = f.proof_source(client)
    g.grant(
        client,
        "domain",
        None,
        {"actions": ["review_feedback", "submit_feedback"]},
        token="owner",
    )
    request = supply.request(client, target) | {"feedback": f.terms(source, "L1")}
    delivery = query(client, request, token="owner")["deliveryRef"]
    assert contract(db, delivery) == ([UUID(first["selection"])], 2, "L1")
    assert get(client, "deliveries/" + delivery, token="owner")["feedback"][
        "verified"
    ] == ["L0"]


@pytest.mark.parametrize(
    ("headers_sent", "loss"),
    [(False, "permission"), (True, "permission"), (True, "binding")],
)
def test_losing_permission_or_binding_stops_declared_handoff_before_body(
    client, db, monkeypatch, headers_sent, loss
):
    body, source, role, _ = origin(client)
    request = body | {"feedback": f.terms(source, "L1")}
    refs = []
    original = JSONResponse.__call__

    async def revoke(self, scope, receive, send):
        ref = self.headers.get("X-Delivery-Ref")
        if not ref:
            return await original(self, scope, receive, send)
        refs.append(ref)
        if headers_sent:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": self.raw_headers,
                }
            )
        if loss == "permission":
            await run_in_threadpool(
                g.change, officer, role, {"actions": ["submit_feedback"]}
            )
        else:
            await run_in_threadpool(rebind, officer, source)
        if headers_sent:
            return await send({"type": "http.response.body", "body": self.body})
        await original(self, scope, receive, send)

    with (
        g.TestClient(service_app(db.settings)) as officer,
        monkeypatch.context() as patch,
    ):
        patch.setattr(JSONResponse, "__call__", revoke)
        if headers_sent:
            with pytest.raises(ConnectionError, match="delivery stopped"):
                query(client, request)
        else:
            query(client, request, status=404)
    assert len(refs) == 1
    detail = get(client, "deliveries/" + refs[0])
    if loss == "permission":
        assert "feedback" not in detail
    else:
        assert detail["feedback"]["verified"] == []
    assert detail["evidence"] is None
    assert detail["observation"] == ("headers_only" if headers_sent else "not_started")
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT (SELECT count(*) FROM service.feedback_contract),
                      (SELECT count(*) FROM service.delivery)"""
        ).fetchone() == (1, 0)


def test_file_contract_covers_all_volumes_and_cannot_be_set_on_resume(
    client, db, monkeypatch
):
    request, source, role, _ = origin(client)
    declared = request | {"feedback": f.terms(source, "L1")}
    app = create_app(
        db.settings, authenticate=g.identify, routes=[service_routes(files=True)]
    )
    with g.TestClient(app) as api:
        first = files.request(api, declared)
        ref = first["deliveryRef"]
        path = "deliveries/" + ref
        pending = get(client, path)
        assert pending["observation"] == "partial"
        assert pending["feedback"]["verified"] == []
        assert pending["feedback"]["missing"] == ["L0", "L1"]
        resume = files.resume(ref, 1, 0)
        files.request(api, declared, resume=resume, status=422)
        original = feedback.evidence

        def finish_between_reads(*args, **kwargs):
            assert files.request(api, request, resume=resume)["deliveryRef"] == ref
            return original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(feedback, "evidence", finish_between_reads)
            during = get(client, path)
            assert during["observation"] == "partial"
            assert during["feedback"]["verified"] == []
        assert get(client, path)["feedback"]["verified"] == ["L0"]
        g.change(client, role, {"actions": ["submit_feedback"]})
        files.request(api, request, resume=files.resume(ref, 0, 0, 1), status=404)
    assert contract(db, ref) == ([UUID(request["inputs"][0]["target"]["ref"])], 2, "L1")
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT (SELECT count(*) FROM service.feedback_contract),
                      (SELECT count(*) FROM service.file_attempt WHERE confirmed_at IS NOT NULL)"""
        ).fetchone() == (1, 2)


def test_repeated_volume_keeps_earlier_complete_receipt_eligible(client, db):
    request, source, _, _ = origin(client)
    original = request["inputs"][0]["target"]["ref"]
    app = create_app(
        db.settings, authenticate=g.identify, routes=[service_routes(files=True)]
    )
    with g.TestClient(app) as api:
        first = files.request(api, request | {"feedback": f.terms(source, "L1")})
        ref = first["deliveryRef"]
        files.request(api, request, resume=files.resume(ref, 1, 0))
        detail = get(client, "deliveries/" + ref)
        proof = f.observation(
            {"deliveryRef": ref, "versions": [original], "members": 2},
            observedAt=detail["confirmedAt"],
        )
        files.request(api, request, resume=files.resume(ref, 0, 0, 1))
    (material,), _ = f.stage(client, source, [proof])
    assert f.verify(client, material)["feedback"]["verified"] == ["L0", "L1"]


def test_unrequested_feedback_does_not_recheck_or_create_a_contract(
    client, db, monkeypatch
):
    request, _, _, _ = origin(client)
    with monkeypatch.context() as patch:

        def unexpected(*args, **kwargs):
            pytest.fail("undeclared handoff used feedback processing")

        patch.setattr(feedback, "recheck_delivery", unexpected)
        patch.setattr(feedback, "_bind_delivery", unexpected)
        query(client, request)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.feedback_contract"
        ).fetchone() == (0,)
