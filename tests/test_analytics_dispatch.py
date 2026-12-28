"""在真实 HTTP 交接和发送之间插入权限变化。不得发送已经失效的证据。"""

from contextlib import contextmanager
from functools import partial

import pytest
from fastapi.concurrency import run_in_threadpool
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from . import test_analytics as analysis
from . import test_analytics_exploration as exploration
from . import test_governance as governance
from .test_analytics_results import result_input, retain
from .test_retrieval import TEXT, call, load, source
from .test_service import get, service_app

db = analysis.db
client = analysis.client


@contextmanager
def change_before_send(monkeypatch, db, callback, *, headers=False):
    changed = []
    send_response = JSONResponse.__call__

    async def interrupt(self, scope, receive, send):
        ref = self.headers.get("X-Delivery-Ref")
        if not ref or changed:
            return await send_response(self, scope, receive, send)
        changed.append(ref)
        if headers:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": self.raw_headers,
                }
            )
        await run_in_threadpool(callback, officer)
        if not headers:
            return await send_response(self, scope, receive, send)
        await send({"type": "http.response.body", "body": self.body})

    with (
        TestClient(service_app(db.settings)) as officer,
        monkeypatch.context() as patch,
    ):
        patch.setattr(JSONResponse, "__call__", interrupt)
        yield
    (ref,) = changed
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT h.interruption,d.id FROM service.handoff h
               LEFT JOIN service.delivery d ON d.id=h.id WHERE h.id=%s""",
            (ref,),
        ).fetchone() == ("headers_only" if headers else "not_started", None)


def test_new_counter_before_send_stops_an_approved_finding(client, db, monkeypatch):
    binding = analysis.numeric_source(client)
    initial, _ = analysis.batch(client, binding, 1, [8, 9])
    confirmation, _ = analysis.batch(client, binding, 3, [7, 8])
    contrary, _ = analysis.batch(client, binding, 5, [1, 2])
    claim = analysis.reserve_claim(client, initial, confirmation)
    result = analysis.assess(client, claim, confirmation)
    issued = analysis.issue(client, [analysis.member(result)])
    assert analysis.finding(client, issued)["status"] == "active"

    def counter(officer):
        assert analysis.assess(officer, result, contrary)["verdict"] == "refuted"

    with change_before_send(monkeypatch, db, counter):
        denied = analysis.finding(client, issued, status=404)
        assert "judgment" not in denied
    assert analysis.finding(client, issued)["status"] == "review_required"


def test_search_denied_after_headers_when_current_access_is_revoked(
    client, db, monkeypatch
):
    binding = source(client, {"v": TEXT}, ["search"])
    item, permission = load(client, binding, [{"v": "visible"}])
    request = {"kind": "search", "inputs": [item], "text": ["v"], "query": "visible"}
    revoke = partial(governance.change, ref=permission, permissions=None)
    with (
        change_before_send(monkeypatch, db, revoke, headers=True),
        pytest.raises(ConnectionError, match="delivery stopped"),
    ):
        call(client, "queries", request)
    call(client, "queries", request, status=404)


def test_original_rights_are_checked_before_sending_a_saved_measurement(
    client, db, monkeypatch
):
    ref, source_rights = retain(client)
    revoke = partial(governance.change, ref=source_rights, permissions=None)
    with change_before_send(monkeypatch, db, revoke):
        analysis.analyze(client, result_input(ref), measure="display", status=404)


def test_cancelled_send_does_not_erase_completed_exploration_cost(
    client, db, monkeypatch
):
    binding = analysis.numeric_source(client, actions=exploration.ACTIONS)
    item, rights = analysis.batch(client, binding, 1, [7, 8, 9])
    rows = exploration.budget(client, "observations", 8)
    jobs = exploration.budget(client, "evaluations", 2)
    revoke = partial(governance.change, ref=rights, permissions=None)
    with change_before_send(monkeypatch, db, revoke):
        call(client, "explorations", {"inputs": [item]}, status=404)
    assert get(client, "budgets/" + rows)["settled"] == "3"
    assert get(client, "budgets/" + jobs)["settled"] == "1"
