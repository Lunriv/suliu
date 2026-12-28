"""P3-AC-21、22、26、35。排序、选择、框架和返回顺序分别交叉核对。"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from itertools import product

import pytest
from pydantic import ValidationError

from suliu.computation.refs import LogicError
from suliu.computation.relational import (
    Column,
    Frame,
    Order,
    Window,
    WindowFunction,
    bind,
    evaluate,
    regroup,
)
from suliu.model.descriptor import FieldSpec, Instant, Integer
from suliu.model.validation import validate_shape

from . import test_analytics_members as members
from .test_relational import LEFT, NUMBER, TEXT, model

db = members.db
client = members.client

TIMESTAMP = FieldSpec(value=Instant(type="instant", precision=6))
INDEX = FieldSpec(value=Integer(type="integer", minimum=0, maximum=1000))
RANKED = model(score=NUMBER, i=INDEX, group=TEXT).model_copy(update={"key": (("i",),)})
TIMED = model(t=TIMESTAMP, i=INDEX, v=NUMBER, group=TEXT).model_copy(
    update={"key": (("i",),)}
)
SCORES = [{"score": str(score), "i": i} for i, score in enumerate([9, 8, 8, 7])]
RANK = WindowFunction(key="r", op="rank")
DENSE = WindowFunction(key="d", op="dense_rank")
NUMBERED = WindowFunction(key="n", op="row_number")
TIE = (Order(path=("i",)),)
START = datetime(2026, 1, 1, 9, tzinfo=UTC)


def window(**changes):
    options = {
        "key": "w",
        "port": "rows",
        "source": LEFT,
        "outputs": [Column(key="id", path=("i",))],
        "order_by": [Order(path=("score",), descending=True)],
        "tie_break": TIE,
    }
    return Window(**(options | changes))


def run(rows, desc=RANKED, **changes):
    return evaluate(bind(window(**changes), (desc,)), (rows,))


def ids(rows):
    return [row["id"] for row in rows]


def test_exact_top_k_peers_replacement_and_returned_order():
    before = [SCORES[i] for i in (3, 2, 0, 1)]
    exact = run(before, top_k=2)
    tied = run(before, top_k=2, with_ties=True)
    assert ids(exact.rows) == [0, 1]
    assert ids(tied.rows) == [0, 1, 2]
    assert ids(run(before, top_k=2, return_order="input").rows) == [0, 1]
    assert ids(run(before, top_k=2, with_ties=True, return_order="input").rows) == [
        2,
        0,
        1,
    ]
    assert not run(before, top_k=0, with_ties=True).rows
    after = [*before, {"i": 4, "score": "10"}]
    assert ids(run(after, top_k=2).rows) == [4, 0]
    assert ids(run(after[0:-1], top_k=2).rows) == [0, 1]
    assert ids(run(before, top_k=50).rows) == [0, 1, 2, 3]
    assert exact.descriptor.key == (("id",),)
    assert exact.descriptor.ordered and exact.descriptor.coverage == "complete"
    facts = exact.explain()
    assert facts["changes"] == {"form": "replace_range", "key": (), "appendOnly": False}
    assert facts["windows"]["partitions"] == [
        {
            "candidates": [2, 3, 1, 0],
            "peers": [(0, 1), (1, 3), (3, 4)],
            "selected": 2,
            "totalOrder": True,
        }
    ]
    assert exact.origins[1][0].row == 3
    assert exact.origins[1][0].controls == {("score",), ("i",)}
    with pytest.raises(LogicError, match="complete_aggregate_required"):
        regroup(exact)


def test_rank_and_dense_rank_do_not_use_the_tie_breaker_as_a_comparison_key():
    result = run(SCORES[::-1], functions=[RANK, DENSE, NUMBERED])
    assert result.rows == [
        {"id": 0, "n": 1, "r": 1, "d": 1},
        {"id": 1, "n": 2, "r": 2, "d": 2},
        {"id": 2, "n": 3, "r": 2, "d": 2},
        {"id": 3, "n": 4, "r": 4, "d": 3},
    ]
    loose = run(SCORES[::-1], functions=[RANK, DENSE], tie_break=())
    assert not loose.descriptor.ordered
    assert [row["r"] for row in loose.rows] == [1, 2, 2, 4]
    assert ids(run(SCORES, top_k=2, tie_break=(), with_ties=True).rows) == [0, 1, 2]
    for changes in ({"functions": [NUMBERED]}, {"top_k": 2}):
        with pytest.raises(LogicError, match="deterministic_order_required"):
            run(SCORES, tie_break=(), **changes)
    dup = [SCORES[0], SCORES[1], SCORES[1]]
    with pytest.raises(LogicError, match="deterministic_order_required"):
        run(dup, RANKED.model_copy(update={"key": ()}), top_k=2)


def timed(minutes, i, number, group="a"):
    return {
        "i": i,
        "v": str(number),
        "group": group,
        "t": (START + timedelta(minutes=minutes)).isoformat(),
    }


def total(key, mode, start=None, end=0, **options):
    return WindowFunction(
        key=key,
        op="sum",
        path=("v",),
        frame=Frame(mode=mode, start=start, end=end, **options),
    )


OPERATIONS = [
    total("rows", "rows", -1),
    total("time", "range", -600),
    total("total", "rows"),
    WindowFunction(key="previous", op="lag", path=("v",)),
    WindowFunction(key="next", op="lead", path=("v",)),
    RANK,
    DENSE,
]
BY_TIME = (Order(path=("t",)),)


def test_rows_and_range_late_insert_with_offsets_prefix_and_trace():
    initial = [timed(0, 0, 2), timed(10, 1, 3), timed(10, 2, 5)]
    # 同一时刻的两种原始表示形成同一比较组。
    initial[2]["t"] = "2026-01-01T17:10:00+08:00"
    caller = {"order_by": BY_TIME, "functions": OPERATIONS}
    old = run(initial, TIMED, **caller)
    assert [(x["rows"], x["time"], x["total"]) for x in old.rows] == [
        ("2.00", "2.00", "2.00"),
        ("5.00", "10.00", "5.00"),
        ("8.00", "10.00", "10.00"),
    ]
    assert [(x["previous"], x["next"]) for x in old.rows] == [
        (None, "3"),
        ("2", "5"),
        ("3", None),
    ]
    assert [(x["r"], x["d"]) for x in old.rows] == [(1, 1), (2, 2), (2, 2)]
    after = [*initial, timed(5, 3, 4)]
    new = run(after, TIMED, **caller)
    assert ids(new.rows) == [0, 3, 1, 2]
    assert [(x["rows"], x["time"], x["total"]) for x in new.rows] == [
        ("2.00", "2.00", "2.00"),
        ("6.00", "6.00", "6.00"),
        ("7.00", "14.00", "9.00"),
        ("8.00", "14.00", "14.00"),
    ]
    assert [(x["previous"], x["next"]) for x in new.rows] == [
        (None, "4"),
        ("2", "3"),
        ("4", "5"),
        ("3", None),
    ]
    assert not validate_shape(new.descriptor, new.rows).conflicts
    facts = new.explain()["windows"]
    assert facts["rows"][0]["functions"]["previous"] == {"status": "boundary"}
    assert facts["rows"][2]["functions"]["time"]["contributors"] == [0, 3, 1, 2]
    assert facts["rows"][2]["functions"]["rows"]["contributors"] == [3, 1]
    assert facts["rows"][2]["functions"]["previous"] == {"source": 3}
    assert {o.row for o in new.origins[2]} == {0, 1, 2, 3}
    assert ids(run(after, TIMED, **caller, return_order="input").rows) == [0, 1, 2, 3]
    json.dumps(new.explain())


def test_selecting_a_prefix_does_not_truncate_its_following_contributions():
    rows = [timed(0, 0, 2), timed(10, 1, 3), timed(10, 2, 5)]
    kept = run(rows, TIMED, functions=OPERATIONS, order_by=BY_TIME, top_k=2)
    assert kept.rows[-1]["next"] == "5" and kept.rows[-1]["time"] == "10.00"
    assert 2 in {o.row for o in kept.origins[1]}
    early = run(rows[:2], TIMED, functions=OPERATIONS, order_by=BY_TIME)
    assert early.rows[-1]["next"] is None and early.rows[-1]["time"] == "5.00"
    with pytest.raises(LogicError, match="work_limit"):
        evaluate(bind(window(top_k=1), (RANKED,)), (SCORES,), max_work=10)


def test_retained_top_k_cannot_supply_a_wider_window(client, db):
    binding = members.analysis.numeric_source(client, actions=["evaluate", "retain"])
    source = members.sequence(client, binding, [9, 7, 8, 6])
    request = members.ranking(source)
    ref = members.retained(client, request, "r")
    reuse = {"outputs": [{"key": "r", "reuse": ref}]}
    direct = members.evaluate(client, request)["outputs"][0]
    same = members.evaluate(client, request | reuse)["outputs"][0]
    assert same["reused"] and same["rows"] == direct["rows"]
    assert same["changes"] == direct["changes"]
    assert [Decimal(row["pair"]) for row in direct["rows"]] == [17, 15]

    # 前两名没有变化，扩大窗口后第 4 名也为第 2 名贡献数值。
    request["definition"]["nodes"][0]["functions"][1]["frame"]["end"] = 2
    rejected = members.call(
        client, "evaluations", {"evaluation": request | reuse}, status=409
    )
    assert rejected["reason"] == "reuse_mismatch"
    current = members.evaluate(client, request)["outputs"][0]
    assert not current["reused"]
    assert [row["identifier"] for row in current["rows"]] == [
        row["identifier"] for row in direct["rows"]
    ]
    assert [Decimal(row["pair"]) for row in current["rows"]] == [24, 21]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (3,)
        assert tx.execute("SELECT count(*) FROM computation.production").fetchone() == (
            1,
        )


def test_partition_and_gap_boundaries_are_not_interchangeable():
    rows = [timed(10, 4, 7, "b"), timed(0, 0, 2), timed(10, 1, 3), timed(1, 3, 4, "b")]
    opts = {"order_by": BY_TIME, "functions": OPERATIONS, "partition_by": [("group",)]}
    result = run(rows, TIMED, top_k=1, **opts)
    assert ids(result.rows) == [0, 3]
    assert [x["next"] for x in result.rows] == ["3", "7"]
    assert [x["previous"] for x in result.rows] == [None, None]
    partial = TIMED.model_copy(update={"coverage": "partial"})
    with pytest.raises(LogicError, match="incomplete_input"):
        run(rows, partial, **opts)
    limited = run(rows, partial, require_complete=False, **opts)
    assert limited.explain()["changes"]["form"] == "snapshot"
    windows = limited.explain()["windows"]
    assert windows["coverage"] == "partial"
    assert windows["rows"][0]["functions"]["previous"]["status"] == "uncovered"
    assert windows["rows"][-1]["functions"]["next"]["status"] == "uncovered"


def test_frame_endpoint_inclusion_descending_axis_and_empty_frames():
    rows = [timed(0, 0, 2), timed(10, 1, 3), timed(10, 2, 5)]
    ops = [
        total("open", "range", -600, start_inclusive=False),
        total("before", "range", -600, end_inclusive=False),
        total("following", "rows", 1, 2),
        WindowFunction(
            key="size", op="count", frame=Frame(mode="rows", start=1, end=2)
        ),
        WindowFunction(key="n", op="lead", offset=2, path=("v",)),
    ]
    forward = run(rows, TIMED, order_by=BY_TIME, functions=ops)
    assert [(x["open"], x["before"]) for x in forward.rows] == [
        ("2.00", None),
        ("8.00", "2.00"),
        ("8.00", "2.00"),
    ]
    assert [(x["following"], x["size"], x["n"]) for x in forward.rows] == [
        ("8.00", 2, "5"),
        ("5.00", 1, None),
        (None, 0, None),
    ]
    reverse = run(
        rows, TIMED, order_by=[Order(path=("t",), descending=True)], functions=ops
    )
    assert ids(reverse.rows) == [1, 2, 0]
    assert [x["before"] for x in reverse.rows] == [None, None, "8.00"]


def test_numeric_distance_does_not_round_or_use_physical_position():
    desc = model(s=NUMBER, i=INDEX, v=NUMBER)
    rows = [
        {"s": f"90071992547409930000000.{c}", "i": i, "v": "1"}
        for i, c in enumerate(("00", "01", "02", "02"))
    ]
    op = total("rolling", "range", "-0.01")
    with localcontext() as ctx:
        ctx.prec = 4
        result = run(
            rows[::-1],
            desc,
            order_by=[Order(path=("s",))],
            functions=[op],
            tie_break=(),
        )
    assert [x["rolling"] for x in result.rows] == ["1.00", "2.00", "3.00", "3.00"]
    assert all(Decimal(x["rolling"]) > 0 for x in result.rows)
    assert not result.descriptor.fields["rolling"].value.additive
    with pytest.raises(LogicError, match="single_range_axis_required"):
        run(
            rows,
            desc,
            functions=[op],
            order_by=[Order(path=("s",)), Order(path=("v",))],
        )


def test_sort_multi_key_missing_and_null_positions_do_not_follow_descending():
    optional = TEXT.model_copy(update={"required": False, "nullable": True})
    desc = model(a=optional, b=TEXT, i=INDEX)
    rows = [
        {"a": None, "b": "m", "i": 0},
        {"b": "z", "i": 1},
        {"a": "x", "b": "b", "i": 2},
        {"a": "x", "b": "a", "i": 3},
        {"a": "", "b": "d", "i": 4},
    ]
    orders = [Order(path=("a",), descending=True, nulls="first"), Order(path=("b",))]
    sorted_rows = run(rows, desc, order_by=orders).rows
    assert ids(sorted_rows) == [0, 3, 2, 4, 1]
    with pytest.raises(ValidationError, match="duplicate_order_key"):
        window(order_by=TIE, tie_break=TIE)
    with pytest.raises(ValidationError, match="invalid_window_frame"):
        WindowFunction(key="invalid", op="sum", path=("v",))


def test_invalid_offsets_and_non_numeric_axes_rejected_before_any_members():
    for operation in (
        total("bad", "rows", "-1"),
        total("bad", "range", -10, -11),
        total("bad", "range", "0.0000001", 1),
    ):
        with pytest.raises(LogicError):
            run([], TIMED, order_by=BY_TIME, functions=[operation])
    with pytest.raises(LogicError, match="single_range_axis_required"):
        run(
            [],
            TIMED,
            order_by=[Order(path=("group",))],
            functions=[total("bad", "range")],
        )
    desc = model(t=TIMESTAMP.model_copy(update={"nullable": True}), v=NUMBER, i=INDEX)
    with pytest.raises(LogicError, match="range_axis_required"):
        run(
            [{"t": None, "i": 1, "v": "1"}],
            desc,
            order_by=BY_TIME,
            functions=OPERATIONS,
        )


def test_changed_control_rechecks_unselected_candidates_but_value_only_rechecks_frames():
    data = [timed(i, i, i) for i in range(5)] + [timed(1, 7, 2, group="b")]
    result = run(
        data,
        TIMED,
        order_by=BY_TIME,
        functions=[total("x", "rows", -1)],
        partition_by=[("group",)],
        top_k=3,
    )
    assert result.affected(0, [4], [("v",)]) == {"rows": [], "inputs": [[]]}
    assert result.affected(0, [4], [("t",)]) == {
        "rows": [0, 1, 2],
        "inputs": [[0, 1, 2, 3, 4]],
    }
    assert result.affected(0, [1], [("v",)]) == {"rows": [1, 2], "inputs": [[0, 1, 2]]}
    assert result.affected(0, [5], [("t",)]) == {"rows": [3], "inputs": [[5]]}


def test_moving_frames_agree_with_independent_rescan_across_gaps_and_empty_boundaries():
    optional = NUMBER.model_copy(update={"required": False, "nullable": True})
    desc = model(s=INDEX, i=INDEX, v=optional)
    samples = [
        (0, "2"),
        (1, None),
        (1, "-5"),
        (5, "3"),
        (6, ""),
        (7, "0"),
        (11, "6"),
        (13, "3"),
    ]
    rows = [
        {"s": s, "i": i, **({"v": x} if x != "" else {})}
        for i, (s, x) in enumerate(samples)
    ]
    offsets = [(None, None), (None, 0), (-3, -1), (-2, 1), (0, 0), (1, 3)]
    for mode, desc_order, incl_l, incl_r, (start, end) in product(
        ("rows", "range"), (False, True), (False, True), (False, True), offsets
    ):
        frame = Frame(
            mode=mode,
            start=start,
            end=end,
            start_inclusive=incl_l,
            end_inclusive=incl_r,
        )
        functions = [
            WindowFunction(key=op, op=op, path=("v",), frame=frame)
            for op in ("sum", "count", "min", "max")
        ] + [
            WindowFunction(key="size", op="count", frame=frame),
            WindowFunction(
                key="avg",
                op="avg",
                path=("v",),
                frame=frame,
                scale=2,
                rounding="half_even",
            ),
        ]
        result = run(
            rows,
            desc,
            order_by=[Order(path=("s",), descending=desc_order)],
            functions=functions,
        )
        sign = -1 if desc_order else 1
        order = sorted(range(len(rows)), key=lambda j: (sign * rows[j]["s"], j))
        for pos, idx in enumerate(order):
            active = []
            for other, member in enumerate(order):
                delta = (
                    other - pos
                    if mode == "rows"
                    else sign * (rows[member]["s"] - rows[idx]["s"])
                )
                if start is not None and (
                    delta < start or (delta == start and not incl_l)
                ):
                    continue
                if end is not None and (delta > end or (delta == end and not incl_r)):
                    continue
                active.append(member)
            values = [
                Decimal(rows[j]["v"]) for j in active if rows[j].get("v") is not None
            ]
            assert result.rows[pos] == {
                "id": idx,
                "size": len(active),
                "count": len(values),
                "sum": f"{sum(values):.2f}" if values else None,
                "min": str(min(values)) if values else None,
                "max": str(max(values)) if values else None,
                "avg": f"{sum(values) / len(values):.2f}" if values else None,
            }
            assert {o.row for o in result.origins[pos]} == {idx, *active}
