"""真实 PostgreSQL 上先授权再构造候选。测量原始排名、可选向量与交接。"""

import math
from uuid import uuid4

import pytest
from psycopg.errors import InsufficientPrivilege

from suliu.computation.retrieval import (
    Search,
    Space,
    Unit,
    compare_at_k,
    rank,
    vector_extension,
)
from suliu.database import Database
from suliu.migrate import upgrade

from . import test_governance as g
from . import test_managed as managed
from .permissions import grant
from .test_lineage import authorize, stop, trace
from .test_postgres import db_settings
from .test_service import get
from .test_sources import submit

client = g.client
TEXT = {"value": {"type": "text"}}
BOOL = {"value": {"type": "boolean"}}
INT = {"value": {"type": "integer", "minimum": 0, "maximum": 1000000}}
VECTOR = {
    "value": {
        "type": "array",
        "items": {"type": "decimal", "precision": 8, "scale": 4},
    },
    "nullable": True,
}
BASE = {"domain": "A", "purpose": "use"}
CONTRACT = {
    "key": "space-v1",
    "model": "encoder",
    "version": "1",
    "contentEncoder": "left",
    "queryEncoder": "right",
    "preprocessing": "raw",
    "compatibilityBasis": "paired",
    "dimensions": 2,
    "metric": "cosine",
    "normalization": "none",
    "vectorPath": ["vec"],
    "spacePath": ["space"],
}


@pytest.fixture
def db(settings, postgres):
    upgrade(postgres)
    return Database(
        db_settings(
            settings,
            postgres,
            max_members=100,
            max_request_bytes=256000,
            max_response_bytes=256000,
            statement_timeout_ms=5000,
        )
    )


def call(client, path, body, status=200, token="user"):
    reply = client.post(
        "/api/v1/" + path,
        headers={"Authorization": "Bearer " + token},
        json=BASE | body,
    )
    assert reply.status_code == status, reply.text
    result = reply.json()
    if "deliveryRef" in result:
        assert reply.headers["X-Delivery-Ref"] == result["deliveryRef"]
    return result


def source(client, fields, actions, key=()):
    binding = g.setup_source(
        client,
        descriptor={
            "grain": "record",
            "ordered": True,
            "key": key,
            "fields": fields,
        },
    )
    grant(client, "domain", None, {"actions": actions})
    return binding


def access(paths):
    return {
        "actions": ["verify_delivery"],
        "read": paths,
        "describe": paths,
        "project": paths,
        "disclose": paths,
        "recipient": "user",
    }


def load(client, binding, rows, permissions=None, *, expected=None):
    batch = submit(
        client, binding, rows, count=len(rows) if expected is None else expected
    )
    ref = batch["submission"]
    terms = permissions or access([[k] for k in rows[0]])
    granted = grant(client, "submission", ref, terms)
    return {
        "role": "source",
        "ordinal": 0,
        "target": {"kind": "source_slice", "ref": ref},
    }, granted["grant"]


def enable_vector(tx):
    if not tx.execute(
        "SELECT 1 FROM pg_available_extensions WHERE name='vector'"
    ).fetchone():
        pytest.skip("pgvector unavailable")
    try:
        tx.execute("CREATE EXTENSION IF NOT EXISTS vector")
    except InsufficientPrivilege:
        pytest.skip("test database cannot enable pgvector")


def test_recall_denominator_and_order():
    assert compare_at_k([1, 2, 3], [2], 2) == {
        "expected": 2,
        "returned": 1,
        "hits": 1,
        "recallAtK": 0.5,
        "sameOrder": False,
    }
    assert compare_at_k([], [], 4)["recallAtK"] is None
    assert compare_at_k([1, 2], [2, 1], 2)["sameOrder"] is False
    with pytest.raises(ValueError):
        compare_at_k([], [], 0)


def test_full_text_only_ranks_visible_rows_and_tracks_actual_offsets(client, db):
    binding = source(client, {"body": TEXT, "ok": BOOL}, ["search"])
    rights = access([["body"]]) | {
        "read": [["body"], ["ok"]],
        "internal": [{"path": ["ok"], "value": True}],
    }
    item, permission = load(
        client,
        binding,
        [
            {"body": "secret amber light amber light amber light", "ok": False},
            {"body": "amber light", "ok": True},
            {"body": "amber light amber light", "ok": True},
        ],
        rights,
    )
    query = {
        "kind": "search",
        "inputs": [item],
        "text": ["body"],
        "query": "amber light",
        "match": "phrase",
        "limit": 1,
    }
    reply = call(client, "queries", query)
    assert reply["counts"] == {
        "rows": 2,
        "withText": 2,
        "withVector": 0,
        "units": 2,
        "candidates": 2,
        "returned": 1,
    }
    assert reply["exact"] and reply["truncated"] and "secret" not in str(reply)
    first = reply["result"][0]
    assert first["rank"] == 1 and first["text"] == "amber light amber light"
    assert first["location"] == {
        "record": 1,
        "start": 0,
        "end": 23,
        "unit": "unicode_scalar",
    }
    assert get(client, "deliveries/" + reply["deliveryRef"])["providedMembers"] == 1
    with db.transaction() as tx:
        original = tx.execute(
            """SELECT o.submission_id,o.source_position,u.start_char,u.end_char,o.paths
               FROM storage.search_unit u JOIN storage.search_origin o USING (build_id,record_no)
               WHERE u.build_id=%s AND u.unit_no=%s""",
            (reply["build"], first["unit"]),
        ).fetchone()
        assert str(original[0]) == item["target"]["ref"]
        assert original[1:] == (2, 0, 23, [["body"]])
        basis = tx.execute(
            "SELECT query_basis FROM service.handoff WHERE id=%s",
            (reply["deliveryRef"],),
        ).fetchone()[0]
        assert "amber" not in str(basis) and "secret" not in str(basis)
    pinned = query | {"expectedBuild": reply["build"]}
    empty = call(client, "queries", pinned | {"query": "secret"})
    assert not empty["result"] and empty["counts"]["candidates"] == 0
    assert empty["build"] == reply["build"] and not empty["truncated"]
    g.change(client, permission, rights | {"positions": [1]})
    assert call(client, "queries", pinned, 409)["reason"] == "version_conflict"
    narrowed = call(client, "queries", query)
    assert narrowed["result"][0]["text"] == "amber light"
    assert narrowed["build"] != reply["build"] and narrowed["counts"]["rows"] == 1
    call(client, "queries", query, 403, token="viewer")


def test_full_text_rejects_lost_positions_only_among_visible_fragments(client):
    binding = source(client, {"body": TEXT}, ["search"])
    complete = "a " * 255 + "b"
    overflow = "a " * 256 + "b"
    item, _ = load(
        client,
        binding,
        [{"body": complete}, {"body": overflow}],
        access([["body"]]) | {"positions": [0]},
    )
    query = {
        "kind": "search",
        "inputs": [item],
        "text": ["body"],
        "query": "a b",
        "match": "phrase",
    }
    (found,) = call(client, "queries", query)["result"]
    assert found["text"] == complete
    repeated, _ = load(client, binding, [{"body": overflow}])
    query["inputs"] = [repeated]
    for mode in ("terms", "phrase"):
        assert (
            call(client, "queries", query | {"match": mode}, 422)["reason"]
            == "shorter_fragments_required"
        )
    split = query | {"chunks": {"size": 510, "overlap": 2}}
    (found,) = call(client, "queries", split)["result"]
    assert found["text"] == "a a b" and found["location"]["start"] == 508
    (substring,) = call(client, "queries", query | {"match": "substring"})["result"]
    assert substring["text"] == overflow


def test_unicode_chunks_media_and_local_correction(client):
    fields = {"body": TEXT, "asset": TEXT, "a": INT, "b": INT, "c": INT, "d": INT}
    binding = source(client, fields, ["search"])
    item, _ = load(
        client,
        binding,
        [
            {
                "body": "甲乙🌊河岸甲乙丙",
                "asset": "original",
                "a": 1,
                "b": 2,
                "c": 9,
                "d": 18,
            },
        ],
    )
    body = {
        "kind": "search",
        "inputs": [item],
        "text": ["body"],
        "query": "🌊河",
        "match": "substring",
        "chunks": {"size": 4, "overlap": 2},
        "media": {
            "kind": "image",
            "asset": ["asset"],
            "left": ["a"],
            "top": ["b"],
            "right": ["c"],
            "bottom": ["d"],
        },
        "change": {"record": 0, "start": 2, "end": 4, "replacementLength": 2},
    }
    result = call(client, "queries", body)
    assert result["affectedUnits"] == [0, 1]
    assert [hit["text"] for hit in result["result"]] == ["甲乙🌊河", "🌊河岸甲"]
    assert result["result"][1]["location"] == {
        "record": 0,
        "start": 2,
        "end": 6,
        "unit": "unicode_scalar",
        "media": {
            "kind": "image",
            "asset": "original",
            "box": [1, 2, 9, 18],
            "unit": "pixel",
        },
    }
    body["change"]["replacementLength"] = 1
    for kind in ("video", "audio"):
        body["media"] = {
            "kind": kind,
            "asset": ["asset"],
            "startMs": ["a"],
            "endMs": ["b"],
        }
        newer = call(client, "queries", body)
        assert newer["build"] != result["build"]
        assert newer["affectedUnits"] == [0, 1, 2]
        assert newer["result"][0]["location"]["media"]["unit"] == "millisecond"
    body["media"]["endMs"] = ["a"]
    assert call(client, "queries", body, 422)["reason"] == "invalid_media_location"
    call(client, "queries", body | {"chunks": {"size": 1, "overlap": 1}}, 422)


def test_build_is_bound_to_identity_and_purpose(client):
    binding = source(client, {"v": TEXT}, ["search"])
    item, _ = load(client, binding, [{"v": "term"}])
    query = {"kind": "search", "inputs": [item], "text": ["v"], "query": "term"}
    original = call(client, "queries", query)
    builds = {original["build"]}
    for who, purpose in (("user", "review"), ("viewer", "use")):
        grant(
            client, "domain", None, {"actions": ["search"]}, token=who, purpose=purpose
        )
        grant(
            client,
            "submission",
            item["target"]["ref"],
            access([["v"]]) | {"recipient": who},
            token=who,
            purpose=purpose,
        )
        body = query | {"purpose": purpose}
        result = call(client, "queries", body, token=who)
        builds.add(result["build"])
        assert result["result"] == original["result"]
        stale = body | {"expectedBuild": original["build"]}
        assert call(client, "queries", stale, 409, who)["reason"] == "version_conflict"
    assert len(builds) == 3


def test_managed_search_and_analysis_preserve_contributors_and_stop(client, db):
    x, y, s, t, adopted, _grant, _second = managed.setup(client, db)
    grant(client, "domain", None, {"actions": ["search", "analyze"]}, token="viewer")
    current = managed.request(client, x)["inputs"]
    fixed = managed.request(client, adopted["content"], "content")["inputs"]
    query = {"kind": "search", "inputs": current, "text": ["v"], "query": "b"}
    summary = {"inputs": current, "method": "frequency", "measure": ["v"]}
    for material in (current, fixed):
        reply = call(client, "queries", query | {"inputs": material}, token="viewer")
        assert [e["text"] for e in reply["result"]] == ["b", "b"]
        assert "gate" not in str(reply) and t not in str(reply)
        evidence = trace(client, reply["deliveryRef"], "delivery")["items"][0]
        assert [part["submission"] for part in evidence["contributions"]] == [s, t]
        data = call(client, "analyses", summary | {"inputs": material}, token="viewer")
        assert data["result"]["frequencies"][0] == {"value": "b", "count": 2}
        with db.transaction() as tx:
            links = tx.execute(
                """SELECT o.submission_id,o.source_position FROM storage.search_origin o
                   JOIN storage.search_unit u USING(build_id,record_no) WHERE u.build_id=%s
                   AND u.unit_no=ANY(%s::bigint[]) ORDER BY u.unit_no""",
                (reply["build"], [hit["unit"] for hit in reply["result"]]),
            ).fetchall()
            assert {(str(ref), pos) for ref, pos in links} == {(s, 1), (t, 0)}
    gate = trace(client, t, scope={"path": ["gate"]})
    assert gate["matched"] == 4
    assert {row["processedOutputs"][0]["key"] for row in gate["items"]} == {
        "analysis",
        "search",
    }
    assert "open" not in str(gate)
    for row in gate["items"]:
        (contribution,) = row["contributions"]
        assert contribution["submission"] == t and contribution["positions"] == [0, 1]
        assert {"operation": "internal_filter", "op": "eq"} in contribution[
            "dependencies"
        ][0]["reasons"]
    stop(client, t, {"path": ["gate"]})
    for material in (current, fixed):
        call(client, "queries", query | {"inputs": material}, 403, "viewer")
        call(client, "analyses", summary | {"inputs": material}, 403, "viewer")
    separate = managed.request(client, y)["inputs"]
    ok = call(client, "queries", query | {"inputs": separate}, token="viewer")
    assert len(ok["result"]) == 1


def test_external_embeddings_space_binding_and_hybrid(client, db):
    binding = source(
        client,
        {"body": TEXT, "vec": VECTOR, "space": TEXT, "ok": BOOL},
        ["search", "register_search_space"],
    )
    rights = access([["body"], ["vec"], ["space"]]) | {
        "read": [["body"], ["vec"], ["space"], ["ok"]],
        "internal": [{"path": ["ok"], "value": True}],
    }
    item, _ = load(
        client,
        binding,
        [
            {
                "body": "hidden alpha",
                "vec": ["1", "0"],
                "space": "incompatible",
                "ok": False,
            },
            {"body": "alpha alpha", "vec": ["0", "1"], "space": "space-v1", "ok": True},
            {"body": "alpha", "vec": ["0.8", "0.6"], "space": "space-v1", "ok": True},
            {"body": "other", "vec": ["1", "0"], "space": "space-v1", "ok": True},
            {"body": "none", "vec": ["0", "0"], "space": "space-v1", "ok": True},
            {"body": "none", "vec": None, "space": "space-v1", "ok": True},
        ],
        rights,
    )
    request = {"inputs": [item], "space": CONTRACT}
    registered = call(client, "search-spaces", request, 201)
    call(client, "search-spaces", request, 409)
    other = call(
        client,
        "search-spaces",
        request | {"space": CONTRACT | {"key": "other", "version": "2"}},
        201,
    )
    vector = {"space": registered["space"], "values": [1, 0]}
    q = {"kind": "search", "inputs": [item], "text": ["body"], "vector": vector}
    with db.transaction() as tx:
        enabled = tx.execute(
            "SELECT FROM pg_extension WHERE extname='vector'"
        ).fetchone()
    if enabled is None:
        assert call(client, "queries", q, 422)["reason"] == "vector_unavailable"
        text = call(
            client,
            "queries",
            {k: v for k, v in q.items() if k != "vector"} | {"query": "alpha"},
        )
        assert len(text["result"]) == 2
    with db.transaction() as tx:
        enable_vector(tx)
    response = call(client, "queries", q)
    assert "hidden" not in str(response) and response["counts"]["rows"] == 5
    assert response["counts"]["withVector"] == 3
    assert [e["text"] for e in response["result"]] == ["other", "alpha", "alpha alpha"]
    mixed = call(client, "queries", q | {"query": "alpha"})
    assert mixed["ranking"]["method"] == "hybrid"
    assert mixed["result"][0]["text"] == "alpha alpha"
    assert mixed["result"][0]["score"] == pytest.approx(1 / 61 + 1 / 63)
    assert mixed["result"][-1]["text"] == "other"
    selected = q | {"query": "alpha", "limit": 1}
    first = call(client, "queries", selected)
    follow = call(
        client, "queries", selected | {"after": first["nextAfter"], "limit": 2}
    )
    assert [*first["result"], *follow["result"]] == mixed["result"]
    assert not follow["truncated"] and "nextAfter" not in follow
    assert (
        call(
            client,
            "queries",
            selected
            | {
                "after": first["nextAfter"],
                "vector": vector | {"values": [0, 1]},
            },
            409,
        )["reason"]
        == "version_conflict"
    )
    authorize(client)
    (report,) = trace(client, follow["deliveryRef"], "delivery")["items"]
    check = report["query"]["retrieval"]
    assert check["space"] == registered["space"]
    assert check["encoder"]["version"] == CONTRACT["version"]
    assert check["encoder"]["contentEncoder"] == CONTRACT["contentEncoder"]
    assert check["encoder"]["queryEncoder"] == CONTRACT["queryEncoder"]
    assert check["scheme"]["pgvector"] and check["scheme"]["rrfSmoothing"] == 60
    assert "compatibilityBasis" not in str(report) and "alpha" not in str(report)
    cross = q | {"vector": vector | {"space": other["space"]}}
    assert call(client, "queries", cross, 422)["reason"] == "incompatible_space"
    for values, reason in [
        ([0, 0], "zero_query_vector"),
        ([1, 2, 3], "invalid_vector"),
    ]:
        assert (
            call(client, "queries", q | {"vector": vector | {"values": values}}, 422)[
                "reason"
            ]
            == reason
        )


def test_pgvector_exact_against_independent_reference(db):
    rows = [(0.0, 1.0), (1.0, 1.0), (1.0, 0.0), (2.0, 0.0), (0.0, 1.0)]
    units = [Unit(i, 0, None, str(list(v)), None) for i, v in enumerate(rows)]
    query = Search(vector={"space": uuid4(), "values": [1, 0]})
    references = {
        "cosine": lambda v: -v[0] / math.hypot(*v),
        "l2": lambda v: math.dist(v, (1, 0)),
        "inner_product": lambda v: -v[0],
    }
    with db.transaction() as tx:
        enable_vector(tx)
        for metric, distance in references.items():
            ordered = sorted(range(len(rows)), key=lambda i: (distance(rows[i]), i))
            hits = rank(
                tx,
                units,
                query,
                Space.model_validate(CONTRACT | {"metric": metric}),
                vector_extension(tx),
            )
            evaluation = compare_at_k(ordered, [h.unit for h in hits], len(rows))
            assert evaluation["recallAtK"] == 1 and evaluation["sameOrder"]
            assert hits[0].score == pytest.approx(
                distance(rows[ordered[0]]) * (1 if metric == "l2" else -1)
            )
