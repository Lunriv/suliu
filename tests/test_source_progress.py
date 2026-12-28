"""真实绑定、可信投递和分区证据。进度只确认接收，修订沿用原有采用与交付规则。"""

from concurrent.futures import ThreadPoolExecutor

from . import test_adoption as a
from . import test_corrections as c
from . import test_governance as g
from . import test_revision_adoption as r
from .permissions import grant, post
from .test_service import get, query

base_db = a.base_db
db = a.db
client = g.client
ORIGIN = {"generation": "first", "partition": "north"}


def access(api, binding):
    return grant(
        api,
        "source",
        binding["source"],
        {"actions": ["inspect_source_progress"]},
        binding=binding["bindingRevision"],
    )


def report(api, binding, **params):
    return get(
        api,
        "sources/" + binding["source"] + "/progress",
        **(
            ORIGIN
            | {"bindingRevision": binding["bindingRevision"], "scope": "batch"}
            | params
        ),
    )


def payload(binding, key, start, end, *, segment=None, **body):
    return {
        "purpose": "send",
        "scope": ["batch"],
        "bindingRevision": binding["bindingRevision"],
        "submissionKey": key,
        "expectedCount": 1,
        "members": [{"v": key}],
        "segment": ORIGIN
        | {"mode": "manifest", "start": start, "end": end}
        | (segment or {}),
    } | body


def deliver(api, binding, key, start, end, *, status=201, **kwargs):
    return post(
        api,
        "sources/" + binding["source"] + "/submissions",
        payload(binding, key, start, end, **kwargs),
        status=status,
    )


def test_receipt_gaps_recovery_paging_and_revocation(client):
    b = g.setup_source(client, descriptor=a.MODEL)
    report(client, b, status=404)
    permit = access(client, b)
    assert report(client, b)["confirmedThrough"] == 0
    tail = deliver(client, b, "tail", 4, 9)
    deliver(client, b, "partial", 0, 2, expectedCount=2)
    deliver(client, b, "unknown", 2, 4, expectedCount=None)
    p = report(client, b)
    assert p["gaps"] == [{"start": 0, "end": 4}]
    assert [x["state"] for x in p["items"]] == ["waiting", "incomplete", "incomplete"]
    assert [x["coverage"] for x in p["items"]] == ["complete", "partial", "unknown"]
    assert p["items"][0]["submission"] == tail["submission"]
    page = report(client, b, limit=1)
    assert page["nextCursor"]
    more = report(client, b, limit=2, cursor=page["nextCursor"])
    assert more["items"] == p["items"][1:] and more["nextCursor"] is None
    report(client, b, partition="other", cursor=page["nextCursor"], status=409)
    deliver(client, b, "first", 0, 2)
    assert (
        report(client, b, cursor=page["nextCursor"], status=409)["reason"]
        == "progress_changed"
    )
    assert report(client, b)["confirmedThrough"] == 2
    deliver(client, b, "bridge", 2, 4)
    p = report(client, b)
    assert p["confirmedThrough"] == 9 and not p["gaps"]
    assert p["items"][0]["state"] == "confirmed"
    assert report(client, b, partition="other")["items"] == []
    assert report(client, b, generation="second")["confirmedThrough"] == 0
    report(client, b, domain="B", status=404)
    report(client, b, token="owner", purpose="send", status=404)
    get(client, "submissions/" + tail["submission"], scope="batch", status=404)
    g.change(client, permit["grant"], None)
    report(client, b, status=404)


def test_segment_validation_replay_and_overlap(client):
    b = g.setup_source(client, descriptor=a.MODEL)
    access(client, b)
    for wrong in [
        {"start": 1},
        {"end": 0},
        {"mode": "cursor"},
        {"mode": "cursor", "after": ["https://example.org"]},
        {"mode": "cursor", "after": ["t" * 257]},
        {"mode": "cursor", "after": ["x"] * 9},
        {"mode": "cursor", "after": ["dbname=local host=temp password=secret"]},
        {"before": ["a"]},
        {"partition": "postgres://user:secret@host"},
    ]:
        deliver(client, b, "bad", 0, 1, segment=wrong, status=422)
    deliver(client, b, None, 0, 1, status=422)
    first = deliver(client, b, "origin", 0, 1)
    grant(
        client,
        "submission",
        first["submission"],
        {"actions": ["receipt"]},
        token="owner",
        purpose="send",
    )
    assert deliver(client, b, "origin", 0, 1, status=200) == first
    assert (
        deliver(client, b, "origin", 0, 2, status=409)["reason"]
        == "submission_conflict"
    )
    assert deliver(client, b, "dup", 0, 1, status=409)["reason"] == "segment_conflict"
    deliver(client, b, "bad-mode", 1, 2, segment={"mode": "snapshot"}, status=409)
    deliver(client, b, "upper", 3, 8)
    deliver(client, b, "overlap", 1, 5, status=409)
    assert report(client, b)["gaps"] == [{"start": 1, "end": 3}]
    deliver(client, b, "better", 1, 3)
    assert report(client, b)["confirmedThrough"] == 8
    deliver(
        client, b, "fresh", 0, 1, segment={"generation": "second", "mode": "snapshot"}
    )
    assert report(client, b, generation="second")["mode"] == "snapshot"


def test_non_contiguous_native_cursor_does_not_promote(client):
    b = g.setup_source(client, descriptor=a.MODEL)
    access(client, b)

    def curs(key, pos, before, after, status=201):
        return deliver(
            client,
            b,
            key,
            pos,
            pos + 1,
            segment={"mode": "cursor", "before": before, "after": after},
            status=status,
        )

    curs("later", 1, ["stamp", "3"], ["stamp", "4"])
    curs("first", 0, None, ["stamp", "2"])
    p = report(client, b)
    assert p["resumeCursor"] == ["stamp", "2"]
    assert p["items"][0]["state"] == "conflict"
    assert p["gaps"] == [{"start": 1, "end": 2}]
    curs("different", 1, ["stamp", "3"], ["stamp", "4"], 409)
    curs("repaired", 1, p["resumeCursor"], ["stamp", "4"])
    assert report(client, b)["confirmedThrough"] == 2
    assert report(client, b)["resumeCursor"] == ["stamp", "4"]


def test_segment_extent_is_lossless_and_gaps_are_bounded(client):
    b = g.setup_source(client, descriptor=a.MODEL)
    access(client, b)
    large = str(2**53 + 1)
    deliver(client, b, "end", "8", large)
    deliver(client, b, "mid", 2, 4)
    head = report(client, b, limit=1)
    assert head["gaps"] == [{"start": 0, "end": 2}] and head["gapsTruncated"]
    assert head["items"][0]["end"] == large
    deliver(client, b, "fill", 0, 2)
    deliver(client, b, "fill2", 4, 8)
    assert report(client, b)["confirmedThrough"] == large


def test_unicode_cursor_and_history_do_not_cross_rebind(client):
    b = g.setup_source(client, descriptor=a.MODEL)
    access(client, b)
    origin = {"generation": "代次 1/2", "partition": "区间#01@组=中"}
    marker = ["2026-05-01 01:23:45+08:00", "甲/乙, 丁:02  "]
    deliver(
        client, b, "first", 0, 1, segment=origin | {"mode": "cursor", "after": marker}
    )
    next_binding = c.rebind(client, b, {"revision": b["contractRevision"]})
    assert report(client, b, **origin)["resumeCursor"] == marker
    report(client, next_binding, **origin, status=404)
    access(client, next_binding)
    assert report(client, next_binding, **origin)["confirmedThrough"] == 0
    deliver(client, next_binding, "next", 0, 3, segment=origin)
    assert report(client, next_binding, **origin)["confirmedThrough"] == 3
    assert report(client, b, **origin)["confirmedThrough"] == 1


def test_two_senders_one_contributing_interval(client):
    b = g.setup_source(client, descriptor=a.MODEL)
    access(client, b)

    def send(key):
        return client.post(
            f"/api/v1/sources/{b['source']}/submissions",
            headers={"Authorization": "Bearer owner"},
            json={"domain": "A"} | payload(b, key, 0, 1),
        ).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(send, ["one", "two"])) == [201, 409]
    assert len(report(client, b)["items"]) == 1


def test_partial_snapshot_and_bad_row_leave_gap(client, db):
    b, _x, _base = c.setup(client, db)
    access(client, b)

    def snapshot(key, pos, complete, members, refs, **kwargs):
        return deliver(
            client,
            b,
            key,
            pos,
            pos + 1,
            segment={"mode": "snapshot"},
            members=members,
            expectedCount=len(members),
            change={
                "action": "replace",
                "generation": "first",
                "references": refs,
                "validFrom": c.DATE,
                "complete": complete,
            },
            **kwargs,
        )

    snapshot("unverified", 0, False, [c.row("a")], [c.identity("k")])
    assert report(client, b)["confirmedThrough"] == 0
    snapshot("verified", 0, True, [c.row("a")], [c.identity("k")])
    snapshot("bad", 1, True, [{"code": "a"}], [c.identity("k", 2)])
    assert report(client, b)["confirmedThrough"] == 1
    assert report(client, b)["items"][-1]["coverage"] == "partial"
    snapshot("repair", 1, True, [c.row("a2")], [c.identity("k", 2)])
    assert report(client, b)["confirmedThrough"] == 2
    snapshot(
        "collision", 2, True, [c.row("tampered")], [c.identity("k", 2)], status=409
    )
    assert report(client, b)["confirmedThrough"] == 2
    snapshot("empty", 2, True, [], [])
    assert report(client, b)["confirmedThrough"] == 3


def test_rebinding_manifest_and_explicit_adoption(client, db):
    b, x, base = c.setup(client, db)
    access(client, b)

    def change(key, pos, action, member, identity, **kwargs):
        return deliver(
            client,
            b,
            key,
            pos,
            pos + 1,
            members=[member],
            change={"generation": "first", "action": action, "references": [identity]},
            **kwargs,
        )["submission"]

    original = change("start", 0, "append", c.row("a"), c.identity("a"))
    r.permit(client, original, x, "append")
    first = a.adopt(client, x, base, a.part(original))
    c.authorize(client)
    grant(client, "dataset", x, r.TARGET, token="viewer")
    grant(client, "content", first["content"], r.TARGET, token="viewer")
    change("missing", 1, "remove", {}, c.identity("a", 3))
    assert report(client, b)["confirmedThrough"] == 1
    patch = change(
        "edit", 1, "patch", [{"path": r.LABEL, "value": None}], c.identity("a", 2, 1)
    )
    r.permit(client, patch, x, "patch", fields=[r.LABEL])
    assert report(client, b)["confirmedThrough"] == 2
    live = r.issue(client, x, [r.LABEL])
    assert query(client, live, token="viewer")["result"] == [{"v0": "old"}]
    second = r.adopt(client, x, base, first, patch)
    assert (
        query(client, live, token="viewer", status=409)["reason"]
        == "selection_conflict"
    )
    assert query(client, r.issue(client, x, [r.LABEL]), token="viewer")["result"] == [
        {"v0": None}
    ]
    assert query(
        client, r.issue(client, first["content"], [r.LABEL], "content"), token="viewer"
    )["result"] == [{"v0": "old"}]
    assert second["selection"] != first["selection"]
    report(client, b, bindingRevision=1, status=404)
