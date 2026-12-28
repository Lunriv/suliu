"""每次续页重新核对可见集合、规则、查询、实发及全局顺序。"""

from functools import partial
from uuid import uuid4

from . import test_governance as governance
from . import test_retrieval as retrieval
from .permissions import grant
from .test_analytics_dispatch import change_before_send
from .test_lineage import authorize, trace
from .test_retrieval import TEXT, access, call, compare_at_k, load, source

db = retrieval.db
client = retrieval.client


def visible(client):
    binding = source(client, {"v": TEXT}, ["search"])
    item, right = load(
        client,
        binding,
        [
            {"v": "河岸"},
            {"v": "河岸河岸"},
            {"v": "河岸"},
            {"v": "河岸支流"},
            {"v": "山谷"},
        ],
    )
    body = {
        "kind": "search",
        "inputs": [item],
        "text": ["v"],
        "query": "河岸",
        "match": "substring",
        "limit": 1,
    }
    return body, right


def test_ranked_pages_recheck_both_message_and_scope(client):
    query, right = visible(client)
    authorize(client)
    first = call(client, "queries", query)
    cursor = first["nextAfter"]
    assert first["truncated"] and cursor == first["deliveryRef"]
    assert first["counts"]["candidates"] == 4 and first["counts"]["returned"] == 1
    more = query | {"after": cursor, "expectedBuild": first["build"], "limit": 2}
    second = call(client, "queries", more)
    last = call(client, "queries", more | {"after": second["nextAfter"]})
    assert (
        "nextAfter" not in last
        and not last["truncated"]
        and last["counts"]["returned"] == 1
    )
    hits = [hit for page in (first, second, last) for hit in page["result"]]
    assert [r["rank"] for r in hits] == [1, 2, 3, 4]
    compare = compare_at_k([1, 0, 2, 3], [r["unit"] for r in hits], 4)
    assert compare["recallAtK"] == 1 and compare["sameOrder"]
    assert len({r["deliveryRef"] for r in (first, second, last)}) == 3
    (verified,) = trace(client, second["deliveryRef"], "delivery")["items"]
    assert [r["rank"] for r in verified["searchHits"]] == [2, 3]
    scope = verified["query"]["retrieval"]
    assert scope["after"] == cursor and scope["limit"] == 2
    assert scope["counts"] == second["counts"] and scope["ranking"] == second["ranking"]
    assert scope["scheme"]["split"] and "河岸" not in str(verified)
    assert scope["scheme"]["lexical"] == "postgres-substring-v1"
    assert "queryDigest" not in str(verified) and "rankingDigest" not in str(verified)
    for changed in (
        {"after": last["deliveryRef"]},
        {"after": str(uuid4())},
        {"query": "河"},
        {"chunks": {"size": 6}},
    ):
        failure = call(client, "queries", query | {"after": cursor} | changed, 409)
        assert failure["reason"] == "version_conflict"
    assert call(client, "queries", more)["result"] == second["result"]
    governance.change(client, right, access([["v"]]) | {"positions": [0, 2, 3]})
    assert (
        call(client, "queries", query | {"after": cursor}, 409)["reason"]
        == "version_conflict"
    )
    new = call(client, "queries", query)
    assert new["build"] != first["build"] and new["counts"]["candidates"] == 3
    assert new["result"][0]["text"] == "河岸"


def test_page_cannot_cross_callers_or_use_unconfirmed_handoff(client, db, monkeypatch):
    query, right = visible(client)
    sub = query["inputs"][0]["target"]["ref"]
    grant(client, "domain", None, {"actions": ["search"]}, token="viewer")
    grant(
        client,
        "submission",
        sub,
        access([["v"]]) | {"recipient": "viewer"},
        token="viewer",
    )
    first = call(client, "queries", query)
    assert (
        call(client, "queries", query | {"after": first["nextAfter"]}, 409, "viewer")[
            "reason"
        ]
        == "version_conflict"
    )
    with change_before_send(
        monkeypatch, db, partial(governance.change, ref=right, permissions=None)
    ):
        call(client, "queries", query, 404)
    with db.transaction() as tx:
        unfinished = tx.execute(
            "SELECT id FROM service.handoff WHERE interruption='not_started'"
        ).fetchone()[0]
    call(client, "queries", query | {"after": first["nextAfter"]}, 404)
    grant(client, "submission", sub, access([["v"]]))
    assert (
        call(client, "queries", query | {"after": str(unfinished)}, 409)["reason"]
        == "version_conflict"
    )
    assert (
        call(client, "queries", query | {"after": first["nextAfter"]})["result"][0][
            "rank"
        ]
        == 2
    )
