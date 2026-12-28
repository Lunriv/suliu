"""多输入的实际选择、共同有效区间和新鲜度都有可拒绝的反例。"""

from copy import deepcopy
from datetime import UTC, datetime

from suliu import storage

from . import test_adoption as a
from . import test_corrections as c
from . import test_governance as g
from . import test_revision_adoption as r
from . import test_virtual as v
from .test_calculations import post
from .test_history import stamp

base_db = a.base_db
db = a.db
client = g.client


def paired(addresses, policy, field="v"):
    slots = [{"role": "term", "ordinal": i} for i in range(len(addresses))]
    keys = [f"P{i}" for i in range(len(addresses))]
    return {
        "definition": {
            "inputs": slots,
            "nodes": [
                {
                    "key": key,
                    "source": slot,
                    "ports": [
                        {"key": "value", "outputs": [{"key": "item", "expr": [field]}]}
                    ],
                }
                for slot, key in zip(slots, keys, strict=True)
            ],
            "outputs": [
                {"key": key, "source": {"node": key, "port": "value"}} for key in keys
            ],
        },
        "inputs": [
            {"source": slot, "target": address}
            for slot, address in zip(slots, addresses, strict=True)
        ],
        "outputs": [{"key": k} for k in keys],
        "consistency": policy,
    }


def test_snapshot_pins_roles_before_switch_and_latest_is_explicit(
    client, db, monkeypatch
):
    binding, model, request, x, _, _ = v.start(client, db)
    intent = deepcopy(request)
    intent["outputs"] = [{"key": "port", "mode": "adopt", "adopt": x}]
    first = post(client, "evaluations", {"evaluation": intent})["outputs"][0]
    yid, candidate = a.create(client, model, key="independent")
    y = {"dataset": yid, "previous": None, "requirement": candidate["requirement"]}
    v.authorize(client, db, y)
    intent["outputs"][0]["adopt"] = y
    other = post(client, "evaluations", {"evaluation": intent})["outputs"][0]
    y["previous"] = other["selection"]
    ref, _ = v.source(client, binding, yid, ("changed",))
    intent["inputs"][0]["target"]["ref"] = ref
    addresses = [{"kind": "dataset", "ref": t["dataset"]} for t in (x, y)]
    read = paired(addresses, {"mode": "snapshot"})
    initial = storage.snapshot_heads
    switched = []

    def switch(tx, selectors):
        fixed = initial(tx, selectors)
        switched.append(
            post(client, "evaluations", {"evaluation": intent})["outputs"][0]
        )
        return fixed

    with monkeypatch.context() as patch:
        patch.setattr(storage, "snapshot_heads", switch)
        values = post(client, "evaluations", {"evaluation": read})["outputs"]
    assert len(switched) == 1
    assert [v["rows"] for v in values] == [[{"item": "u"}, {"item": "z"}]] * 2
    latest = post(
        client, "evaluations", {"evaluation": paired(addresses, {"mode": "latest"})}
    )["outputs"]
    assert latest[1]["rows"] == [{"item": "changed"}]
    assert latest[0]["resolvedInputs"][0]["target"]["selections"] == [
        first["selection"]
    ]
    old = addresses[1] | {"selections": [other["selection"]]}
    post(
        client, "evaluations", {"evaluation": paired([old], {"mode": "snapshot"})}, 409
    )
    post(
        client,
        "evaluations",
        {"evaluation": paired([request["inputs"][0]["target"]], {"mode": "latest"})},
        422,
    )
    bounded = {"mode": "bounded", "maxAgeSeconds": 3600, "maxSkewSeconds": 3600}
    post(client, "evaluations", {"evaluation": paired(addresses, bounded)})
    for key in ("maxAgeSeconds", "maxSkewSeconds"):
        error = post(
            client,
            "evaluations",
            {"evaluation": paired(addresses, bounded | {key: 0})},
            422,
        )
        assert error["reason"] == "age_unproven"


def test_common_cutoff_authoritative_interval_and_middle_gap(client, db):
    binding, dataset, candidate = c.setup(client, db)
    g.grant(client, "domain", None, {"actions": ["evaluate"]}, token="viewer")

    def receive(key, left, right):
        ref = c.send(
            client,
            binding,
            "append",
            [c.row(key)],
            [c.identity(key, 1)],
            validFrom=stamp(left),
            validUntil=stamp(right),
        )["submission"]
        paths = [["code"]]
        g.grant(
            client,
            "submission",
            ref,
            {
                "read": paths,
                "project": paths,
                "disclose": paths,
                "describe": paths,
                "recipient": "viewer",
            },
            token="viewer",
        )
        return {"kind": "source_slice", "ref": ref}

    def fixed(target, base, first, second):
        for part in (first, second):
            r.permit(client, part["ref"], target, "append")
        receipt = a.adopt(
            client, target, base, a.part(first["ref"]), a.part(second["ref"], 1)
        )
        content = receipt["content"]
        g.grant(client, "dataset", target, r.TARGET, token="viewer")
        g.grant(client, "content", content, r.TARGET, token="viewer")
        return {"kind": "content", "ref": content, "dataset": target}

    x, y = receive("x", 0, 10), receive("y", 2, 11)
    head, tail = receive("head", 2, 5), receive("tail", 7, 10)
    gap = fixed(dataset, candidate, head, tail)
    model = candidate["modelRevision"]
    adjacent = fixed(
        *a.create(client, model, "adjacent"), receive("a", 2, 5), receive("b", 5, 10)
    )
    covered = fixed(*a.create(client, model, "covered"), x, y)
    known = datetime.now(UTC).isoformat()
    rule = {"mode": "common", "since": stamp(2), "until": stamp(10), "knownAt": known}

    def read(parts, policy, status=200):
        return post(
            client,
            "evaluations",
            {"evaluation": paired(parts, policy, "code")},
            status,
            token="viewer",
        )

    assert read([x, y], rule)["outputs"][0]["rows"] == [{"item": "x"}]
    # 同一端的各段必须分别覆盖请求区间。同一外边界和无缝相邻均不能替代该证明。
    for target, expected in ((gap, ["head", "tail"]), (adjacent, ["a", "b"])):
        rows = read([x, target], {"mode": "snapshot"})["outputs"][1]["rows"]
        assert sorted(row["item"] for row in rows) == expected
        denied = read([x, target], rule, 422)
        assert (
            denied["reason"] == "common_cutoff_unproven" and "deliveryRef" not in denied
        )
    rows = read([x, covered], rule)["outputs"][1]["rows"]
    assert sorted(row["item"] for row in rows) == ["x", "y"]
    for parts, condition in (
        ([x, tail], rule),
        ([x, y], rule | {"until": stamp(11)}),
        ([x, y], rule | {"knownAt": stamp(0)}),
    ):
        assert read(parts, condition, 422)["reason"] == "common_cutoff_unproven"


def test_same_content_different_position_grants_keep_separate_reads(
    client, db, monkeypatch
):
    binding, dataset, base = c.setup(client, db)
    ref = c.send(
        client,
        binding,
        "append",
        [c.row(k) for k in "abcd"],
        [c.identity(k) for k in "abcd"],
    )["submission"]
    r.permit(client, ref, dataset, "append")
    content = a.adopt(client, dataset, base, a.part(ref))["content"]
    g.grant(client, "domain", None, {"actions": ["evaluate"]}, token="viewer")
    # 当前选择可见全部，位置授权只适用于固定版。两者实际指向同一份内容。
    current = {"kind": "dataset", "ref": dataset}
    fixed = {"kind": "content", "ref": content, "dataset": dataset}
    positions = {"dataset": [0, 1, 2, 3], "content": [1, 3]}
    g.grant(client, "dataset", dataset, r.TARGET, token="viewer")
    g.grant(
        client,
        "content",
        content,
        r.TARGET | {"positions": positions["content"]},
        token="viewer",
    )
    reads = []
    original = storage.open_read

    def record(tx, source, *args, **kwargs):
        reads.append(list(source.positions))
        return original(tx, source, *args, **kwargs)

    monkeypatch.setattr(storage, "open_read", record)
    for targets in ([current], [fixed], [current, fixed], [fixed, current]):
        reads.clear()
        request = paired(targets, {"mode": "snapshot"}, "code")
        response = post(client, "evaluations", {"evaluation": request}, token="viewer")
        expected = [positions[target["kind"]] for target in targets]
        assert sorted(reads) == sorted(expected)
        assert {
            out["key"]: sorted(row["item"] for row in out["rows"])
            for out in response["outputs"]
        } == {f"P{i}": ["abcd"[p] for p in group] for i, group in enumerate(expected)}
        with db.transaction() as tx:
            assert tx.execute(
                """SELECT ordinal,input_scope->'readPositions' FROM service.delivery_input
                   WHERE delivery_id=%s AND content_id=%s ORDER BY ordinal""",
                (response["deliveryRef"], content),
            ).fetchall() == list(enumerate(expected))
