"""02.4 通过公开描述定位历史。K1/K2/K3 各自的期望区间独立于实现。"""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import test_adoption as a
from . import test_corrections as c
from . import test_governance as g
from . import test_revision_adoption as r
from .test_lineage import authorize, inventory, stop, trace
from .test_service import USE, get, query

base_db = a.base_db
db = a.db
client = g.client


def stamp(day):
    return (datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=day)).isoformat()


def request(api, target, day=None, known=None, field="code"):
    options = {"target": target, "kind": "dataset", "operation": "query"}
    if day is not None:
        options["validAt"] = stamp(day)
    if known:
        options["knownAt"] = known
    spec = get(api, "capabilities", token="viewer", **options)
    (op,) = spec["operations"]
    assert [field] in op["fields"]["project"]
    return USE | {"inputs": op["inputs"], "projection": [{"path": [field], "key": "v"}]}


def read(api, target, day=None, known=None, field="code"):
    return query(api, request(api, target, day, known, field), token="viewer")


def test_four_views(client, db):
    binding, x, base = c.setup(client, db)
    y, other = a.create(client, base["modelRevision"], "peer")
    authorize(client)
    for target in (x, y):
        g.grant(client, "dataset", target, r.TARGET, token="viewer")

    def send(value, n, l, u):
        action = "append" if n == 1 else "patch"
        rows = [c.row(value)] if n == 1 else [[{"path": ["code"], "value": value}]]
        ref = c.send(
            client,
            binding,
            action,
            rows,
            [c.identity("k", n, n - 1 or None)],
            validFrom=stamp(l),
            validUntil=stamp(u),
        )["submission"]
        r.permit(client, ref, x, action, y)
        return ref

    origin = send("A", 1, 0, 100)
    one = a.adopt(client, x, base, a.part(origin))
    peer = a.adopt(client, y, other, a.part(origin))
    g.grant(client, "content", one["content"], r.TARGET, token="viewer")
    pinned = r.issue(client, one["content"], [["code"]], "content")
    b = send("B", 2, 30, 60)
    two = r.adopt(client, x, base, one, b)
    peer = r.adopt(client, y, other, peer, b)
    cutoff = peer["adoptedAt"]
    original = request(client, y, 55)
    old = query(client, original, token="viewer")
    assert old["result"] == [{"v": "B"}]
    receipt = "deliveries/" + old["deliveryRef"]
    proof = get(client, receipt, token="viewer")
    assert proof["contents"] == old["contents"] and proof["providedMembers"] == 1
    last = send("C", 3, 50, 80)
    three = r.adopt(client, x, base, two, last)

    def fact(known=None):
        return trace(
            client, origin, scope={"position": 0}, validAt=stamp(55), knownAt=known
        )["sourceFact"]

    assert fact(cutoff)["submission"] == b and fact()["submission"] == last
    assert read(client, x, 55)["result"] == [{"v": "C"}]
    assert read(client, y, 55)["result"] == [{"v": "B"}]
    updated = r.adopt(client, y, other, peer, last)
    assert query(client, original, 409, "viewer")["reason"] == "selection_conflict"
    assert read(client, y, 55, cutoff)["result"] == [{"v": "B"}]
    assert (
        read(client, y, None, cutoff)["contents"][0]["selection"] == peer["selection"]
    )
    assert read(client, y, 55)["contents"][0]["selection"] == updated["selection"]
    assert query(client, pinned, token="viewer")["result"] == [{"v0": "A"}]
    for basis, expected in [(one, "AAAAAAA"), (two, "AABBAAA"), (three, "AABCCCA")]:
        for day, v in zip((0, 29, 30, 50, 60, 79, 80), expected, strict=True):
            response = read(client, x, day, basis["adoptedAt"])
            assert response["result"] == [{"v": v}]
            assert response["contents"][0]["timeBasis"]["content"] == basis["content"]
    assert read(client, x, 100)["result"] == []
    back = trace(client, old["deliveryRef"], "delivery")["items"][0]
    (part,) = back["contributions"]
    assert part["submission"] == b and part["correction"] == b
    assert part["previousContent"] != part["content"] == peer["content"]
    assert part["timeBasis"] == old["contents"][0]["timeBasis"]
    with a.running_server(db.settings, a.service_app) as server:
        proc = subprocess.run(
            ["node", str(Path(__file__).parents[1] / "workbench/tests/managed.cjs")],
            input=json.dumps(
                {
                    "base": str(server.base_url).rstrip("/"),
                    "x": x,
                    "history": {"seed": origin, "valid": stamp(55), "cutoff": cutoff},
                }
            ),
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
            encoding="utf8",
        )
        assert proc.returncode == 0, proc.stderr
    historic = request(client, y, 55, cutoff)
    stop(client, b, {"path": ["code"]})
    query(client, historic, 403, "viewer")
    assert read(client, x, 55)["result"] == [{"v": "C"}]
    assert get(client, receipt, token="viewer") == proof
    assert trace(client, old["deliveryRef"], "delivery")["items"][0] == back
    get(client, receipt, token="user", status=404)


def test_mixed_versions_distinguish_local_positions(client, db):
    binding, x, base = c.setup(client, db)
    authorize(client)
    g.grant(client, "dataset", x, r.TARGET, token="viewer")
    seed = c.send(
        client,
        binding,
        "append",
        [c.row("a"), c.row("a")],
        [c.identity("left"), c.identity("right")],
        validFrom=stamp(0),
    )["submission"]
    r.permit(client, seed, x, "append")
    one = a.adopt(client, x, base, a.part(seed))
    patch = c.send(
        client,
        binding,
        "patch",
        [[{"path": ["code"], "value": "b"}]],
        [c.identity("right", 2, 1)],
        validFrom=stamp(5),
        validUntil=stamp(10),
    )["submission"]
    r.permit(client, patch, x, "patch")
    two = r.adopt(client, x, base, one, patch)
    reply = read(client, x, 4)
    assert reply["result"] == [{"v": "a"}] * 2 and len(reply["contents"]) == 2
    details = trace(client, reply["deliveryRef"], "delivery")["items"][0][
        "contributions"
    ]
    assert {
        (d["content"], tuple(d["logical"]), tuple(d["positions"])) for d in details
    } == {(two["content"], (1,), (0,)), (one["content"], (1,), (1,))}
    assert [(d["slicePositions"], d["logical"]) for d in details] == [
        ([0], [1]),
        ([1], [1]),
    ]
    assert sorted(v["v"] for v in read(client, x, 5)["result"]) == ["a", "b"]
    stop(client, one["content"], {"position": 0}, "content")
    same = request(client, x, 10)
    assert query(client, same, token="viewer")["result"] == reply["result"]
    stop(client, one["content"], {"position": 1}, "content")
    query(client, same, 403, "viewer")
    assert sorted(v["v"] for v in read(client, x, 5)["result"]) == ["a", "b"]


def test_partial_removal_is_an_input_until_superseded(client, db):
    binding, x, base = c.setup(client, db)
    authorize(client)
    g.grant(client, "dataset", x, r.TARGET, token="viewer")
    seed = c.send(
        client,
        binding,
        "append",
        [c.row("A"), c.row("B")],
        [c.identity("k"), c.identity("j")],
        validFrom=stamp(0),
    )["submission"]
    r.permit(client, seed, x, "append")
    one = a.adopt(client, x, base, a.part(seed))
    rem = c.send(
        client,
        binding,
        "remove",
        [{}],
        [c.identity("k", 2, 1)],
        validFrom=stamp(5),
        validUntil=stamp(7),
    )["submission"]
    r.permit(client, rem, x, "remove")
    two = r.adopt(client, x, base, one, rem)
    sent = read(client, x)
    assert sent["result"] == [{"v": "B"}]
    after = read(client, x, 5)
    assert len(read(client, x, 4)["result"]) == 2
    more = c.send(
        client,
        binding,
        "append",
        [c.row("C")],
        [c.identity("z")],
        validFrom=stamp(5),
    )["submission"]
    r.permit(client, more, x, "append")
    three = r.adopt(client, x, base, two, more)
    later = read(client, x)
    scope = {"position": 0}
    page = trace(client, rem, scope=scope)
    assert {i["deliveryRef"] for i in page["items"]} == {
        i["deliveryRef"] for i in (sent, after, later)
    }
    assert not trace(client, rem, scope={"path": ["code"]})["matched"]
    assert trace(client, seed, scope=scope)["provided"] == 1
    parts = trace(client, sent["deliveryRef"], "delivery")["items"][0]["contributions"]
    (absence,) = [p for p in parts if p["submission"] == rem]
    assert absence["membership"] == "remove" and absence["positions"] == [0]
    assert not absence["dependencies"] and not absence["logical"]
    replacement = c.send(
        client,
        binding,
        "replace",
        [c.row("D")],
        [c.identity("d")],
        complete=True,
        expected=1,
        validFrom=stamp(8),
    )["submission"]
    r.permit(client, replacement, x, "replace")
    r.adopt(client, x, base, three, replacement)
    assert read(client, x)["result"] == [{"v": "D"}]
    fixed = request(client, x, 5, three["adoptedAt"])
    order = stop(client, rem, scope)
    assert inventory(client, order)["provided"] == 3
    query(client, fixed, 403, "viewer")
    assert read(client, x)["result"] == [{"v": "D"}]
    assert len(read(client, x, 7)["result"]) == 3
    assert len(read(client, x, 5, one["adoptedAt"])["result"]) == 2


def test_period_exit_replacement_switchback_and_invalid_time(client, db):
    binding, x, base = c.setup(client, db)
    authorize(client)
    g.grant(client, "dataset", x, r.TARGET, token="viewer")
    first = c.send(
        client, binding, "append", [c.row("a")], [c.identity("k")], validFrom=stamp(0)
    )["submission"]
    r.permit(client, first, x, "append")
    one = a.adopt(client, x, base, a.part(first))
    rem = c.send(
        client,
        binding,
        "remove",
        [{}],
        [c.identity("k", 2, 1)],
        validFrom=stamp(5),
        validUntil=stamp(7),
    )["submission"]
    r.permit(client, rem, x, "remove")
    two = r.adopt(client, x, base, one, rem)
    rep = c.send(
        client,
        binding,
        "replace",
        [],
        [],
        complete=True,
        validFrom=stamp(8),
        validUntil=stamp(9),
    )["submission"]
    r.permit(client, rep, x, "replace")
    three = r.adopt(client, x, base, two, rep)
    for day in (4, 5, 6, 7, 8, 9):
        assert read(client, x, day)["result"] == (
            [] if day in (5, 6, 8) else [{"v": "a"}]
        )
    a.adopt(
        client,
        x,
        base | {"content": one["content"], "expectedSelection": three["selection"]},
    )
    assert read(client, x, 5)["result"] == [{"v": "a"}]
    assert read(client, x, 5, three["adoptedAt"])["result"] == []
    assert trace(client, rem)["provided"] == 3
    assert trace(client, rep)["provided"] == 1
    assert trace(client, rem, scope={"path": ["code"]})["provided"] == 0
    stop(client, rep)
    assert read(client, x, 5, three["adoptedAt"])["result"] == []
    for invalid in ("2025-01-01T00:00:00", "2025-01-01T00:00:00.0000001Z"):
        get(
            client,
            "capabilities",
            target=x,
            kind="dataset",
            validAt=invalid,
            status=422,
            token="viewer",
        )
    get(
        client,
        "capabilities",
        target=one["content"],
        dataset=x,
        kind="content",
        validAt=stamp(5),
        status=422,
        token="viewer",
    )
    assert (
        get(
            client,
            "capabilities",
            target=x,
            kind="dataset",
            knownAt="2000-01-01T00:00:00Z",
            operation="query",
            token="viewer",
        )["operations"]
        == []
    )


def test_ordered_occurrences_and_same_time_selection(client, db):
    binding, x, base = c.setup(
        client, db, c.POLICY | {"identity": "occurrence"}, c.DESC | {"ordered": True}
    )
    g.grant(client, "dataset", x, r.TARGET, token="viewer")
    origin = c.send(
        client, binding, "append", [c.row("a"), c.row("a")], validFrom=stamp(0)
    )["submission"]
    r.permit(client, origin, x, "append")
    first = a.adopt(client, x, base, a.part(origin, positions=[1, 0]))
    edit = c.send(
        client,
        binding,
        "patch",
        [[{"path": ["code"], "value": "b"}]],
        [{"position": 0}],
        baseContent=first["content"],
        validFrom=stamp(10),
        validUntil=stamp(20),
    )["submission"]
    r.permit(client, edit, x, "patch")
    second = r.adopt(client, x, base, first, edit)
    exit_ref = c.send(
        client,
        binding,
        "remove",
        [{}],
        [{"position": 1}],
        baseContent=second["content"],
        validFrom=stamp(15),
        validUntil=stamp(25),
    )["submission"]
    r.permit(client, exit_ref, x, "remove")
    last = r.adopt(client, x, base, second, exit_ref)
    for day, expected in [(9, "aa"), (10, "ba"), (15, "b"), (20, "a"), (25, "aa")]:
        assert read(client, x, day)["result"] == [{"v": v} for v in expected]
    # 人工制造同一微秒的两个采用，以真实的目标内选择次序消歧。
    with db.transaction() as tx:
        tx.execute(
            "UPDATE storage.adoption SET effective_at=%s WHERE id=%s",
            (last["adoptedAt"], second["selection"]),
        )
    result = read(client, x, 15, last["adoptedAt"])
    assert result["contents"][0]["timeBasis"]["selection"] == last["selection"]
    assert result["result"] == [{"v": "b"}]
