"""同批授权成员更换表示后，用独立穷举基准逐页核覆盖、次序、分母和历史。"""

from math import hypot

from . import test_retrieval as r
from .test_lineage import authorize, trace

db = r.db
client = r.client


def test_local_media_changes_only_affect_overlapping_authorized_parts_of_same_version(
    client, db
):
    fields = {
        "body": r.TEXT,
        "asset": r.TEXT,
        "left": r.INT,
        "top": r.INT,
        "right": r.INT,
        "bottom": r.INT,
        "visible": r.BOOL,
    }
    binding = r.source(client, fields, ["search"])
    rows = []
    for version, box, visible in (
        ("v1", (0, 0, 10, 10), True),
        ("v1", (10, 0, 20, 10), False),
        ("v1", (10, 0, 20, 10), True),
        ("v1", (19, 9, 30, 20), True),
        ("v2", (10, 0, 20, 10), True),
    ):
        rows.append(
            {"body": "region", "asset": version, "visible": visible}
            | dict(zip(("left", "top", "right", "bottom"), box, strict=True))
        )
    access = r.access([[k] for k in fields if k != "visible"]) | {
        "read": [[k] for k in fields],
        "internal": [{"path": ["visible"], "value": True}],
    }
    item, _ = r.load(client, binding, rows, access)
    query = {"kind": "search", "inputs": [item], "text": ["body"], "query": "region"}
    image = {
        "kind": "image",
        **{k: [k] for k in ("asset", "left", "top", "right", "bottom")},
    }
    body = query | {"media": image}
    first = r.call(client, "queries", body)
    assert first["counts"]["rows"] == 4
    update = {"kind": "image", "record": 0, "box": [10, 0, 19, 10]}
    selected = body | {"change": update, "expectedBuild": first["build"]}
    answer = r.call(client, "queries", selected)
    assert answer["affectedUnits"] == [1]
    assert r.call(
        client, "queries", selected | {"change": update | {"box": [9, 9, 20, 12]}}
    )["affectedUnits"] == [0, 1, 2]
    assert r.call(client, "queries", selected | {"change": update | {"record": 3}})[
        "affectedUnits"
    ] == [3]
    for invalid in ({"box": [0, 0, 0, 0]}, {"record": 4}, {"asset": "probe"}):
        r.call(client, "queries", selected | {"change": update | invalid}, 422)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT query_basis#>'{basis,affectedUnits}' FROM service.handoff WHERE id=%s",
            (answer["deliveryRef"],),
        ).fetchone() == ([1],)
    for kind in ("audio", "video"):
        clip = {
            "kind": kind,
            "asset": ["asset"],
            "startMs": ["left"],
            "endMs": ["right"],
        }
        change = {
            "kind": kind,
            "record": 0,
            "start": 10,
            "end": 19,
            "replacementLength": 9,
        }
        req = query | {"media": clip, "change": change}
        assert r.call(client, "queries", req)["affectedUnits"] == [1]
        for shifted in (
            {"replacementLength": 0},
            {"start": 19, "replacementLength": 1},
        ):
            assert r.call(client, "queries", req | {"change": change | shifted})[
                "affectedUnits"
            ] == [1, 2]
        r.call(client, "queries", req | {"change": update}, 422)


def test_rebuilding_same_visible_set_with_a_new_space_requires_new_pages(client, db):
    with db.transaction() as tx:
        r.enable_vector(tx)
    fields = {
        "body": r.TEXT,
        "vec": r.VECTOR,
        "space": r.TEXT,
        "next": r.VECTOR,
        "version": r.TEXT,
        "visible": r.BOOL,
    }
    binding = r.source(client, fields, ["search", "register_search_space"])
    before = [(1, 0), (0, 1), (1, 0), (3, 4), (0, 0), None]
    after = [(1, 2), (1, 0), (2, 0), (0, 1), (0, 0), None]
    rows = [
        {
            "body": str(i),
            "vec": old,
            "space": "space-v1",
            "next": new,
            "version": "space-v2",
            "visible": True,
        }
        for i, (old, new) in enumerate(zip(before, after, strict=True))
    ]
    rows.insert(
        1,
        {
            "body": "excluded",
            "vec": [1, 0],
            "space": "hidden-v1",
            "next": [1, 0],
            "version": "hidden-v2",
            "visible": False,
        },
    )
    permissions = r.access([[k] for k in fields if k != "visible"]) | {
        "read": [[k] for k in fields],
        "internal": [{"path": ["visible"], "value": True}],
    }
    item, _ = r.load(client, binding, rows, permissions)
    authorize(client)
    previous = None
    first_pages = []
    for vectors, contract in (
        (before, r.CONTRACT),
        (
            after,
            r.CONTRACT
            | {
                "key": "space-v2",
                "version": "2",
                "vectorPath": ["next"],
                "spacePath": ["version"],
            },
        ),
    ):
        identity = r.call(
            client, "search-spaces", {"inputs": [item], "space": contract}, 201
        )["space"]
        request = {
            "kind": "search",
            "inputs": [item],
            "text": ["body"],
            "vector": {"space": identity, "values": [1, 0]},
            "limit": 2,
        }
        if previous:
            for stale in (
                {"expectedBuild": previous["build"]},
                {"after": previous["nextAfter"]},
            ):
                assert (
                    r.call(client, "queries", request | stale, 409)["reason"]
                    == "version_conflict"
                )
        first = r.call(client, "queries", request)
        second = r.call(client, "queries", request | {"after": first["nextAfter"]})
        assert (
            first["counts"]
            == second["counts"]
            == {
                "rows": 6,
                "withText": 6,
                "withVector": 4,
                "units": 6,
                "candidates": 4,
                "returned": 2,
            }
        )
        assert first["exact"] and first["truncated"] and not second["truncated"]
        assert "nextAfter" not in second and first["build"] == second["build"]
        baseline = sorted(
            (i for i, v in enumerate(vectors) if v and hypot(*v)),
            key=lambda i: (-vectors[i][0] / hypot(*vectors[i]), i),
        )
        hits = first["result"] + second["result"]
        assert [hit["rank"] for hit in hits] == [1, 2, 3, 4]
        for k in (2, 4, 10):
            checks = r.compare_at_k(baseline, [int(hit["text"]) for hit in hits], k)
            assert checks["sameOrder"] and checks["recallAtK"] == 1
        assert "excluded" not in str(hits)
        first_pages.append((first["deliveryRef"], contract["version"], first["build"]))
        previous = first
    assert len({x[-1] for x in first_pages}) == 2
    for receipt, version, build in first_pages:
        (logged,) = trace(client, receipt, "delivery")["items"]
        assert logged["query"]["retrieval"]["encoder"]["version"] == version
        assert logged["query"]["build"] == build


def test_empty_authorized_set_has_no_units_candidates_or_recall_denominator(client, db):
    binding = r.source(client, {"visible": r.BOOL, "text": r.TEXT}, ["search"])
    permissions = r.access([["text"]]) | {
        "read": [["text"], ["visible"]],
        "internal": [{"path": ["visible"], "value": True}],
    }
    item, _ = r.load(
        client, binding, [{"visible": False, "text": "private"}], permissions
    )
    answer = r.call(
        client,
        "queries",
        {"kind": "search", "inputs": [item], "text": ["text"], "query": "private"},
    )
    assert not any(answer["counts"].values()) and not answer["result"]
    assert "nextAfter" not in answer and not answer["truncated"]
    assert r.compare_at_k([], [], 1)["recallAtK"] is None
    assert "private" not in str(answer)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM storage.search_unit WHERE build_id=%s",
            (answer["build"],),
        ).fetchone() == (0,)
        assert tx.execute(
            "SELECT count(*) FROM storage.search_origin WHERE build_id=%s",
            (answer["build"],),
        ).fetchone() == (0,)
