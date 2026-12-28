"""P3-AC-13–16、25、26。用本地出现核对关联，不用投影值代替成员身份。"""

import json
from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from suliu.computation.refs import InputRef, LogicError
from suliu.computation.relational import (
    Join,
    JoinField,
    JoinKey,
    bind,
    evaluate,
    requirements,
)
from suliu.model.comparison import Operation
from suliu.model.descriptor import (
    DataDescriptor,
    DecimalType,
    FieldSpec,
    MappingBody,
    MappingEnd,
    Scalar,
)
from suliu.model.mapping import MappingRequest, resolve_mapping
from suliu.model.registry import Domain, ResolvedModel
from suliu.model.validation import validate_shape

TEXT = FieldSpec(value=Scalar(type="text"))
NUMBER = FieldSpec(
    value=DecimalType(
        type="decimal",
        precision=30,
        scale=2,
        unit="u",
        dimension="amount",
        additive=True,
    )
)
LEFT = InputRef(role="a")
RIGHT = InputRef(role="b")


def model(**fields):
    return DataDescriptor(
        fields=fields, grain="item", coverage="complete", ordered=True
    )


def out(side, path, key=None):
    return JoinField(side=side, path=(path,), key=key or path)


def join(how="inner", **changes):
    projections = [out("left", "l")]
    if how in ("inner", "left"):
        projections.append(out("right", "r"))
    arguments = {
        "key": "j",
        "port": "rows",
        "left": LEFT,
        "right": RIGHT,
        "how": how,
        "on": (JoinKey(left=("k",), right=("k",)),),
        "outputs": projections,
    }
    return Join(**(arguments | changes))


BASE = model(k=TEXT, l=TEXT).model_copy(update={"key": (("l",),)})
OTHER = model(k=TEXT, r=TEXT).model_copy(update={"key": (("r",),)})
BEFORE = [{"k": "1", "r": "x"}, {"k": "1", "r": "y"}]
AFTER = [*BEFORE, {"k": "2", "r": "z"}, {"k": "2", "r": "w"}]
ROWS = [{"l": "a", "k": "1"}, {"l": "b", "k": "1"}, {"l": "c", "k": "2"}]


@pytest.mark.parametrize(
    "how, before, after",
    [
        ("inner", ["ax", "ay", "bx", "by"], ["ax", "ay", "bx", "by", "cz", "cw"]),
        ("left", ["ax", "ay", "bx", "by", "c-"], ["ax", "ay", "bx", "by", "cz", "cw"]),
        ("semi", ["a", "b"], ["a", "b", "c"]),
        ("anti", ["c"], []),
    ],
)
def test_join_occurrences_and_first_and_last_matches(how, before, after):
    node = join(how)
    bound = bind(node, (BASE, OTHER))
    results = [evaluate(bound, (ROWS, right)) for right in (BEFORE, AFTER, BEFORE)]
    assert results[0] == results[2]
    for result, expected in zip(results, [before, after, before], strict=True):
        assert result.rows == [
            {"l": item[0], "r": None if item[1] == "-" else item[1]}
            if len(item) == 2
            else {"l": item}
            for item in expected
        ]
        assert validate_shape(result.descriptor, result.rows).valid == list(
            range(len(expected))
        )
        assert not result.explain()["changes"]["appendOnly"]
        json.dumps(result.explain())
    initial = results[0]
    evidence = initial.explain()["matching"]
    assert evidence["left"]["observed"] == [2, 2, 0]
    assert evidence["right"]["observed"] == [2, 2]
    assert evidence["matchedPairs"] == 4 and evidence["unmatched"] == [2]
    assert results[1].explain()["matching"]["matchedPairs"] == 6
    assert initial.demands[1].controls == {("k",)}
    assert initial.demands[1].source == RIGHT
    if how in ("semi", "anti"):
        assert not initial.demands[1].values
        assert initial.descriptor.key == (("l",),)
        assert all(
            not o.values for uses in initial.origins for o in uses if o.input == 1
        )
    if how == "semi":
        assert [(o.input, o.row) for o in initial.origins[0]] == [
            (0, 0),
            (1, 0),
            (1, 1),
        ]
    if how == "anti":
        assert evidence["rightRange"] == [0, 2]
        assert [(o.input, o.row) for o in initial.origins[0]] == [(0, 2)]
    if how in ("left", "inner"):
        assert [[o.row for o in uses] for uses in initial.origins[:4]] == [
            [0, 0],
            [0, 1],
            [1, 0],
            [1, 1],
        ]
        if how == "left":
            assert evidence["padded"] == [4] and not initial.descriptor.key
            assert not results[1].explain()["matching"]["padded"]
        else:
            assert initial.descriptor.key == (("l",), ("r",))


def test_absence_padding_source_null_and_nested_missing_do_not_collapse():
    optional = TEXT.model_copy(update={"required": False, "nullable": True})
    nested = FieldSpec(
        value={"type": "object", "fields": {"v": optional}}, nullable=True
    )
    left = model(k=nested, l=TEXT)
    right = model(k=optional, r=optional)
    node = join("left", on=[JoinKey(left=("k", "v"), right=("k",))])
    rows = [{"k": {"v": k}, "l": str(i)} for i, k in enumerate(["", "x", None])] + [
        {"k": {}, "l": "3"},
        {"k": None, "l": "4"},
    ]
    other = [{"k": "", "r": None}, {"k": "x"}, {"k": None}, {}]
    originals = deepcopy((rows, other))
    result = evaluate(bind(node, (left, right)), (rows, other))
    assert result.rows == [
        {"l": "0", "r": None},
        {"l": "1"},
        {"l": "2", "r": None},
        {"l": "3", "r": None},
        {"l": "4", "r": None},
    ]
    assert result.explain()["matching"]["padded"] == [2, 3, 4]
    assert len(result.origins[0]) == 2 and len(result.origins[2]) == 1
    assert (rows, other) == originals
    assert not validate_shape(result.descriptor, result.rows).conflicts


@pytest.mark.parametrize("coverage", ["partial", "unknown"])
def test_unproven_absence_is_neither_padding_nor_a_successful_anti_join(coverage):
    right = OTHER.model_copy(update={"coverage": coverage})
    for how in ("anti", "left", "inner", "semi"):
        with pytest.raises(LogicError, match="incomplete_input"):
            bind(join(how), (BASE, right))
        partial = join(how, require_complete=False)
        result = evaluate(bind(partial, (BASE, right)), (ROWS, BEFORE))
        facts = result.explain()["matching"]
        assert not facts["left"]["verified"]
        assert facts["left"]["pending"] == [2]
        assert not facts["unmatched"] and not facts["padded"]
        assert all(row["l"] != "c" for row in result.rows)
        assert result.explain()["changes"]["form"] == "snapshot"
    proof = evaluate(bind(join("anti"), (BASE, OTHER)), (ROWS, []))
    assert proof.rows == [{"l": x} for x in "abc"]


def test_batch_identity_uses_only_permitted_pairs_and_does_not_invent_keys():
    node = join("anti", on=(), identity=True, require_complete=False)
    assert not requirements(node)[1].controls and not requirements(node)[1].values
    bound = bind(node, (BASE, OTHER))
    with pytest.raises(LogicError, match="identity_required"):
        evaluate(bound, (ROWS, BEFORE))
    identities = {
        (0, 0): True,
        (0, 1): False,
        (1, 0): False,
        (1, 1): None,
        (2, 0): False,
        (2, 1): False,
    }
    result = evaluate(bound, (ROWS, BEFORE), identities=identities)
    assert result.rows == [{"l": "c"}]
    assert result.descriptor.coverage == "partial"
    assert result.explain()["matching"]["left"]["pending"] == [1]
    assert [(o.input, o.row) for o in result.origins[0]] == [(0, 2), (1, 0), (1, 1)]
    with pytest.raises(LogicError, match="unresolved_identity"):
        strict = join("anti", on=(), identity=True)
        evaluate(bind(strict, (BASE, OTHER)), (ROWS, BEFORE), identities=identities)
    both = join(identity=True, require_complete=False)
    result = evaluate(bind(both, (BASE, OTHER)), (ROWS, BEFORE), identities=identities)
    assert result.rows == [{"l": "a", "r": "x"}]
    assert result.explain()["matching"]["examinedPairs"] == 4


def test_self_join_distinguishes_ordinal_and_retains_legal_duplicates():
    node = join(
        right=InputRef(role=LEFT.role, ordinal=1),
        outputs=[
            out("left", "l"),
            out("right", "l", "other"),
        ],
    )
    result = evaluate(bind(node, (BASE, BASE)), (ROWS, ROWS))
    assert [(x["l"], x["other"]) for x in result.rows] == [
        ("a", "a"),
        ("a", "b"),
        ("b", "a"),
        ("b", "b"),
        ("c", "c"),
    ]
    assert [d.source.ordinal for d in result.demands] == [0, 1]
    with pytest.raises(ValidationError, match="distinct_roles_required"):
        join(right=LEFT)
    with pytest.raises(ValidationError, match="match_condition_required"):
        join(on=())
    with pytest.raises(ValidationError, match="existence_has_no_right_projection"):
        join("anti", outputs=[out("right", "r")])


def mapped(a, b, *, maximum=None, minimum=0, fields=None, options=None):
    models = [
        ResolvedModel(Domain("org", name), uuid4(), uuid4(), "v1", "v1", desc, None)
        for name, desc in (("A", a), ("B", b))
    ]
    ends = [
        MappingEnd(
            domain=m.domain.key,
            revision=m.revision,
            role=m.domain.key.lower(),
            grain=m.descriptor.grain,
            identity="occurrence",
            unmatched="keep",
            matches={"minimum": minimum, "maximum": maximum},
            **(options or {}),
        )
        for m in models
    ]
    ref = uuid4()
    body = MappingBody(
        kind="mapping",
        source=ends[0],
        target=ends[1],
        direction="forward",
        fields=fields or [{"source": ["k"], "target": ["k"], "relation": "equivalent"}],
        purposes=["test"],
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        valid_until=datetime(2026, 2, 1, tzinfo=UTC),
    )
    request = MappingRequest(
        revisions=(ref,),
        writer_domain="A",
        reader_domain="B",
        writer_role="a",
        reader_role="b",
        target_grain="item",
        valid_at=body.valid_from,
    )
    operations = tuple(Operation(action="equality", path=f.source) for f in body.fields)
    return resolve_mapping(*models, request, operations, "test", {ref: body})


def test_mapping_and_measured_cardinality_are_not_interchangeable():
    mapping = mapped(BASE, OTHER, maximum=1)
    node = join(mapping=mapping.revision)
    with pytest.raises(LogicError, match="mapping_required"):
        bind(node, (BASE, OTHER))
    for bad in (
        mapping.model_copy(update={"status": "ambiguous"}),
        mapping.model_copy(update={"revision": uuid4()}),
        mapping.model_copy(update={"direction": None}),
    ):
        with pytest.raises(LogicError, match="mapping_unresolved"):
            bind(node, (BASE, OTHER), mapping=bad)
    with pytest.raises(LogicError, match="mapping_role"):
        bind(join(left=RIGHT, right=LEFT), (BASE, OTHER), mapping=mapping)
    bound = bind(node, (BASE, OTHER), mapping=mapping)
    with pytest.raises(LogicError, match="maximum_cardinality") as exc:
        evaluate(bound, (ROWS, BEFORE))
    assert exc.value.location == ("left", 0)
    with pytest.raises(LogicError, match="maximum_cardinality") as exc:
        evaluate(bound, (ROWS, BEFORE[:1]))
    assert exc.value.location == ("right", 0)
    measured = evaluate(bound, (ROWS[:1], BEFORE[:1]))
    assert measured.descriptor.key == (("l",), ("r",))
    facts = measured.explain()["matching"]["left"]
    assert facts["expected"]["proof"] == "declared" and facts["observed"] == [1]
    with pytest.raises(LogicError, match="minimum_cardinality"):
        minimum = bind(join(), (BASE, OTHER), mapping=mapped(BASE, OTHER, minimum=1))
        evaluate(minimum, (ROWS, BEFORE))


def test_joint_key_normalizes_only_by_approved_rule_and_explicit_mapping():
    left = model(k=TEXT, n=NUMBER, l=TEXT)
    other_unit = NUMBER.value.model_copy(update={"unit": "v"})
    right = model(k=TEXT, x=FieldSpec(value=other_unit), r=TEXT)
    mapping = mapped(
        left,
        right,
        fields=[
            {"source": ["k"], "target": ["k"], "relation": "equivalent"},
            {
                "source": ["n"],
                "target": ["x"],
                "relation": "conversion",
                "conversion": {"rule": "scale", "rounding": "exact"},
            },
        ],
    )
    assert mapping.status == "resolved"
    node = join(
        mapping=mapping.revision,
        on=[JoinKey(left=("k",), right=("k",)), JoinKey(left=("n",), right=("x",))],
    )
    bound = bind(node, (left, right), mapping=mapping)
    rows = [
        {"k": "x", "l": "a", "n": "900719925474099300"},
        {"k": "y", "l": "b", "n": "900719925474099300"},
    ]
    other = [
        {"k": "x", "r": "u", "x": "9007199254740993.0"},
        {"k": "x", "r": "v", "x": "9007199254740993.01"},
    ]
    with pytest.raises(LogicError, match="conversion_required"):
        evaluate(bound, ([], []))
    result = evaluate(bound, (rows, other), conversions={"scale": "0.01"})
    assert result.rows == [{"l": "a", "r": "u"}]
    with pytest.raises(LogicError, match="inexact_result"):
        evaluate(
            bound, ([rows[0] | {"n": "0.01"}], other), conversions={"scale": "0.01"}
        )
    with pytest.raises(LogicError, match="unmapped_field"):
        bind(
            join(on=[JoinKey(left=("n",), right=("k",))]),
            (left, right),
            mapping=mapping,
        )
    with pytest.raises(LogicError, match="incompatible_match"):
        bind(join(on=node.on), (left, right))


def test_missing_key_policy_and_incompatible_meanings_are_enforced():
    optional = TEXT.model_copy(update={"required": False, "nullable": True})
    left, right = model(k=optional, l=TEXT), model(k=optional, r=TEXT)
    mapping = mapped(left, right, options={"missing": "reject", "nulls": "unmatched"})
    node = bind(join("anti"), (left, right), mapping=mapping)
    with pytest.raises(LogicError, match="missing_match_key"):
        evaluate(node, ([{"l": "x"}], []))
    assert evaluate(node, ([{"k": None, "l": "x"}], [{"k": None}])).rows == [{"l": "x"}]
    incompatible = model(k=TEXT.model_copy(update={"meaning": "other"}), r=TEXT)
    with pytest.raises(LogicError, match="incompatible_match"):
        bind(join(), (BASE, incompatible))


def test_limits_reject_large_intermediate_or_probe_cost_before_final_count():
    with pytest.raises(LogicError, match="intermediate_limit"):
        evaluate(bind(join(), (BASE, OTHER)), (ROWS, BEFORE), max_rows=3)
    with pytest.raises(LogicError, match="work_limit"):
        evaluate(bind(join("anti"), (BASE, OTHER)), (ROWS, BEFORE), max_work=12)
    with pytest.raises(LogicError, match="intermediate_limit"):
        evaluate(bind(join("anti"), (BASE, OTHER)), (ROWS, BEFORE), max_rows=2)


def test_key_change_rechecks_old_and_new_buckets_including_absent_rows():
    before = [*BEFORE, {"k": "3", "r": "z"}]
    after = [*BEFORE, {"k": "2", "r": "z"}]
    bound = bind(join("anti"), (BASE, OTHER))
    old, new = (evaluate(bound, (ROWS, right)) for right in (before, after))
    assert old.rows == [{"l": "c"}] and not new.rows
    # 原键不在左侧，另一批中该右项首次排除了左侧第三个成员。
    assert old.affected(1, [2], [("k",)]) == {"rows": [], "inputs": [[], [2]]}
    assert new.affected(1, [2], [("k",)]) == {"rows": [], "inputs": [[2], [2]]}
    assert old.affected(1, [0], [("r",)]) == {"rows": [], "inputs": [[], []]}
    paired = evaluate(bind(join("left"), (BASE, OTHER)), (ROWS, AFTER))
    assert paired.affected(1, [1], [("r",)])["rows"] == [1, 3]
    assert paired.affected(1, [1], [("k",)])["rows"] == [0, 1, 2, 3]
    with pytest.raises(LogicError, match="invalid_member_position"):
        paired.affected(1, [4])
