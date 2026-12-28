"""同一接收者跨用途领取互斥统计量。传输开始和正文有可能到达是不同事实。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from starlette.responses import JSONResponse

from suliu.service import delivery

from . import test_governance as g
from .test_calculations import SLOT, post
from .test_materializations import later
from .test_service import AUTH, USE, get, permissions

db = g.db
client = g.client


@pytest.fixture
def request_for(client):
    ref = str(g.load_batch(client))
    rights = {"actions": ["evaluate", "register_computation", "retain"]}
    for purpose in ("use", "separate"):
        g.grant(client, "domain", None, rights, purpose=purpose)
        g.grant(
            client, "submission", ref, permissions() | {"count": True}, purpose=purpose
        )
    source = {"node": "select", "port": "yes"}
    graph = {
        "inputs": [SLOT],
        "nodes": [
            {
                "key": "select",
                "source": SLOT,
                "ports": [
                    {
                        "key": "yes",
                        "predicate": {
                            "op": "eq",
                            "args": [["flag"], {"literal": "yes"}],
                        },
                        "outputs": [{"key": "member", "expr": ["name"]}],
                    }
                ],
            },
            *(
                {
                    "key": key,
                    "port": "statistics",
                    "source": src,
                    "scalar": True,
                    "measures": [{"key": "n", "op": "count"}],
                }
                for key, src in (("all", SLOT), ("subset", source))
            ),
            {
                "key": "note",
                "ports": [{"key": "note", "expr": {"literal": "independent"}}],
            },
        ],
        "outputs": [
            {"key": key, "source": {"node": key, "port": "statistics"}}
            for key in ("all", "subset")
        ]
        + [{"key": "note", "source": {"node": "note", "port": "note"}}],
    }
    rev = post(
        client,
        "computations",
        {"namespace": "scope", "shortKey": "counts", "definition": graph},
        201,
    )["revision"]
    for purpose in ("use", "separate"):
        g.grant(
            client,
            "calculation",
            rev,
            {
                "actions": ["call"],
                "exclusive": [
                    {"output": key, "scopeKey": "population", "alternative": key}
                    for key in ("all", "subset")
                ],
            },
            purpose=purpose,
        )

    def body(*ports, purpose="use", retain=False):
        mode = {"mode": "reference", "expiresAt": later()} if retain else {}
        return {
            "purpose": purpose,
            "evaluation": {
                "revision": rev,
                "outputs": [{"key": k, **mode} for k in ports],
                "inputs": [
                    {"source": SLOT, "target": {"kind": "source_slice", "ref": ref}}
                ],
            },
        }

    return body


def test_exclusive_inline_exposes_only_selected_count_not_subgroup_statistics(
    client, request_for
):
    item = post(client, "evaluations", request_for("subset"))["outputs"][0]
    assert item["rows"] == [{"n": "1"}] and not item.get("evidence")
    post(client, "evaluations", request_for("all"), 403)


def test_selected_count_can_be_repeated_with_an_unrelated_output(client, request_for):
    first = post(client, "evaluations", request_for("all"))
    again = post(client, "evaluations", request_for("all", "note"))
    assert again["deliveryRef"] != first["deliveryRef"]
    assert first["outputs"][0]["rows"] == [{"n": "2"}]
    assert {item["key"]: item["rows"] for item in again["outputs"]} == {
        "all": [{"n": "2"}],
        "note": [{"note": "independent"}],
    }
    denied = post(client, "evaluations", request_for("subset", "note"), 403)
    assert "outputs" not in denied and "deliveryRef" not in denied


def test_unclaimed_references_expose_no_counts_and_inherit_exclusion(
    client, request_for
):
    declined = post(client, "evaluations", request_for("all", "subset"), 403)
    assert "outputs" not in declined
    saved = post(client, "evaluations", request_for("all", "subset", retain=True))
    a, b = saved["outputs"]
    for item in (a, b):
        assert "members" not in item and "rows" not in item and not item.get("evidence")
        assert "members" not in get(client, "results/" + item["resultRef"])
    first = post(client, "deliveries", {"kind": "result", "resultRef": a["resultRef"]})
    assert first["outputs"][0]["rows"] == [{"n": "2"}]
    post(client, "queries", {"kind": "result", "resultRef": b["resultRef"]}, 403)
    post(client, "evaluations", request_for("subset", purpose="separate"), 403)
    assert post(client, "evaluations", request_for("all", purpose="separate"))[
        "outputs"
    ][0]["rows"] == [{"n": "2"}]


def test_overlapping_recipients_cannot_obtain_both_counts(
    client, db, request_for, monkeypatch
):
    start = Barrier(2)
    admit = delivery.admit_alternatives

    def simultaneous(tx, identity, terms):
        if terms:
            start.wait(timeout=15)
        return admit(tx, identity, terms)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(delivery, "admit_alternatives", simultaneous)
        futures = [
            pool.submit(
                client.post, "/api/v1/evaluations", json=USE | body, headers=AUTH
            )
            for body in (request_for("all"), request_for("subset", purpose="separate"))
        ]
        responses = [job.result(timeout=25) for job in futures]
    assert sorted(r.status_code for r in responses) == [200, 403]
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM service.disclosure_scope"
        ).fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (1,)


@pytest.mark.parametrize("body_may_have_arrived", [False, True])
def test_only_confirmed_no_body_releases_the_alternative(
    client, request_for, monkeypatch, body_may_have_arrived
):
    async def interrupt(response, scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": response.raw_headers,
            }
        )
        if body_may_have_arrived:
            await send(
                {
                    "type": "http.response.body",
                    "body": response.body[:12],
                    "more_body": True,
                }
            )
        raise ConnectionError("interrupted")

    with monkeypatch.context() as patch, pytest.raises(ConnectionError):
        patch.setattr(JSONResponse, "__call__", interrupt)
        post(client, "evaluations", request_for("all"))
    result = post(
        client,
        "evaluations",
        request_for("subset"),
        403 if body_may_have_arrived else 200,
    )
    if not body_may_have_arrived:
        assert result["outputs"][0]["rows"] == [{"n": "1"}]
