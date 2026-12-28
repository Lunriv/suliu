"""U09 的统计口径、独立复核和正式采纳。在实际来源与授权上按 HTTP 检验。"""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, localcontext
from threading import Barrier
from uuid import uuid4

import pytest

from suliu import analytics
from suliu.analysis.methods import exact, number

from . import test_governance as g
from . import test_retrieval as retrieval
from .test_lineage import authorize, trace
from .test_retrieval import INT, TEXT, access, call, load, source
from .test_service import get

db = retrieval.db
client = retrieval.client

AMOUNT = {
    "value": {
        "type": "decimal",
        "dimension": "distance",
        "unit": "m",
        "precision": 31,
        "scale": 5,
        "additive": True,
    },
    "required": False,
    "nullable": True,
}
TIME = {
    "value": {"type": "instant", "precision": 6},
    "required": False,
    "nullable": True,
}
GROUP = {"value": {"type": "enum", "vocabulary": "level", "values": ["a", "b", "c"]}}
RULE = {
    "statistic": "mean",
    "direction": "above",
    "threshold": "5.000",
    "minimumSupport": 2,
}
OWNER = ["analyze", "adopt_finding"]


def numeric_source(client, *, actions=None, fields=None):
    return source(
        client,
        {"id": INT, "x": AMOUNT, **(fields or {})},
        actions or OWNER,
        key=[["id"]],
    )


def batch(client, binding, start, values, **kwargs):
    return load(
        client,
        binding,
        [{"id": str(start + i), "x": str(v)} for i, v in enumerate(values)],
        **kwargs,
    )


def analyze(client, item, method="describe", measure="x", status=200, **kwargs):
    return call(
        client,
        "analyses",
        {
            "inputs": [item],
            "method": method,
            "measure": [measure],
            **kwargs,
        },
        status,
    )


def reserve_claim(client, item, confirmation, rule=None):
    return analyze(
        client,
        item,
        criterion=(rule or RULE) | {"independentBy": ["id"]},
        confirmation=confirmation,
    )


def assess(client, prior, item=None, status=200):
    return call(
        client,
        f"claims/{prior['claimRef']}/assessments",
        {
            "previous": prior["assessmentRef"],
            **({"inputs": [item]} if item else {}),
        },
        status,
    )


def member(assessment, required=True):
    return {
        "claimRef": assessment["claimRef"],
        "assessmentRef": assessment["assessmentRef"],
        "required": required,
    }


def issue(client, claims, prior=None, status=201, **kwargs):
    return call(
        client,
        "findings" if prior is None else f"findings/{prior['findingRef']}/revisions",
        {
            "claims": claims,
            "basis": "verified",
            **({"previous": prior["revision"]} if prior else {}),
            **kwargs,
        },
        status,
    )


def finding(client, item, status=200, **params):
    return get(
        client,
        f"findings/{item['findingRef']}/revisions/{item['revision']}",
        status=status,
        **params,
    )


def test_measurement_ignores_process_decimal_precision():
    with localcontext() as context:
        context.prec = 3
        assert (
            number(exact("9007199254740993.000001") + exact("0.000009"))
            == "9007199254740993.00001"
        )
        assert (
            number(exact("0.00000000001") / 3)
            == "0.000000000003333333333333333333333333333333333"
        )
        assert number(-exact("0.01") / 4) == "-0.0025"


def test_numeric_counts_no_missing_imputation_and_domain_permission(client):
    binding = numeric_source(client)
    item, _ = load(
        client,
        binding,
        [
            {"id": 1, "x": "9007199254740993.001"},
            {"id": 2, "x": "-9007199254740992.999"},
            {"id": 3, "x": "0.000"},
            {"id": 4},
            {"id": 5, "x": None},
        ],
    )
    result = analyze(client, item, criterion=RULE)
    assert result["counts"] == {
        "rows": 5,
        "observed": 3,
        "missing": 1,
        "null": 1,
        "unknownTime": 0,
        "outsideWindow": 0,
    }
    assert result["result"]["sum"] == "0.002"
    assert result["result"]["meanFraction"] == {"numerator": "1", "denominator": "1500"}
    assert result["result"]["median"] == "0"
    assert result["verdict"] == "inconclusive" and result["missingEvidence"] == [
        "complete_observations"
    ]
    assert get(client, "deliveries/" + result["deliveryRef"])["providedMembers"] == 1
    assert (
        analyze(client, item, measure="id", status=422)["reason"] == "measure_required"
    )
    call(
        client,
        "analyses",
        {"inputs": [item], "method": "describe", "measure": ["x"]},
        403,
        token="viewer",
    )
    call(
        client,
        "analyses",
        {"inputs": [item], "method": "describe", "measure": ["x"], "result": ["fake"]},
        422,
    )
    call(
        client,
        "analyses",
        {"inputs": [item], "method": "causality", "measure": ["x"]},
        422,
    )


def test_denominators_use_only_the_authorized_projected_slice_before_windowing(client):
    binding = numeric_source(
        client, fields={"gate": TEXT, "category": GROUP, "time": TIME}
    )
    window = {
        "path": ["time"],
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-02T00:00:00Z",
    }
    shared = {"gate": "admit", "category": "a", "time": window["start"]}
    predicate = {"path": ["category"], "op": "eq", "value": "a"}
    rows = [
        {"x": "999999"},
        {"x": "888888", "gate": "deny"},
        {"x": "777777", "category": "b"},
        {"x": "84", "time": window["end"]},
        {"x": "90", "time": None},
        {},
        {"x": None},
        {"x": "6"},
        {"x": "8"},
    ]
    visible = [["x"], ["time"], ["category"]]
    rights = access(visible) | {
        "positions": list(range(1, len(rows))),
        "read": [*visible, ["gate"]],
        "internal": [{"path": ["gate"], "value": "admit"}],
        "filters": [predicate],
    }
    item, _ = load(
        client,
        binding,
        [shared | {"id": str(i)} | row for i, row in enumerate(rows)],
        permissions=rights,
    )
    observed = analyze(client, item, filter=predicate, window=window, criterion=RULE)
    assert observed["population"] == "authorized_slice"
    assert observed["counts"] == {
        "rows": 6,
        "observed": 2,
        "missing": 1,
        "null": 1,
        "outsideWindow": 1,
        "unknownTime": 1,
    }
    assert observed["result"]["meanFraction"] == {"numerator": "7", "denominator": "1"}
    assert observed["verdict"] == "inconclusive"
    assert all(
        s not in str(observed)
        for s in ("gate", "admit", "deny", "999999", "888888", "777777")
    )
    assert assess(client, observed)["counts"] == observed["counts"]
    analyze(client, item, filter=predicate | {"value": "b"}, window=window, status=403)
    authorize(client)
    (summary,) = trace(client, observed["deliveryRef"], "delivery")["items"]
    (part,) = summary["processingInputs"]
    assert part["readPositions"] == [3, 4, 5, 6, 7, 8]
    assert "admit" not in str(summary) and "deny" not in str(summary)


def test_windows_trend_distribution_anomaly_and_contribution(client):
    binding = numeric_source(
        client, fields={"period": TEXT, "category": GROUP, "time": TIME}
    )
    values = [
        ("a", "old", "10", "2026-01-01T00:00:00Z"),
        ("b", "old", "20", "2026-01-01T08:00:00+08:00"),
        ("a", "new", "15", "2026-01-02T00:00:00Z"),
        ("b", "new", "15", "2026-01-02T01:00:00Z"),
        ("b", "other", "200", None),
    ]
    rows = [
        {"id": i, "x": amount, "time": when, "period": period, "category": category}
        for i, (category, period, amount, when) in enumerate(values)
    ]
    item, _ = load(client, binding, rows)
    trend = analyze(client, item, "trend", by=["time"])
    assert [p["count"] for p in trend["result"]["series"]] == [2, 1, 1]
    assert trend["result"]["change"] == "0" and trend["result"]["unknownOrder"] == 1
    window = {
        "path": ["time"],
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-02T00:00:00Z",
    }
    first = analyze(client, item, window=window)
    assert first["result"]["sum"] == "30" and first["counts"]["outsideWindow"] == 2
    assert first["counts"]["unknownTime"] == 1
    analyze(client, item, window=window | {"end": window["start"]}, status=422)
    dist = analyze(client, item, "frequency", "category")
    assert dist["result"]["frequencies"] == [
        {"value": "b", "count": 3},
        {"value": "a", "count": 2},
    ]
    anom = analyze(client, item, "anomaly")
    assert anom["result"]["outliers"] == [{"record": 4, "value": "200"}]
    assert "no_causal_inference" in anom["limitations"]
    comparison = {"path": ["period"], "current": "new", "reference": "old"}
    diagnostic = analyze(
        client, item, "contribution", by=["category"], comparison=comparison
    )
    decomposition = diagnostic["result"]
    assert [
        decomposition[k] for k in ("positive", "negative", "change", "residual")
    ] == ["5", "-5", "0", "0"]
    assert sum(Decimal(v["change"]) for v in decomposition["groups"]) == 0
    assert decomposition["unassigned"] == 1
    assert "no_causal_inference" in diagnostic["limitations"]
    missing = analyze(
        client,
        item,
        "contribution",
        by=["category"],
        comparison=comparison | {"current": "none"},
    )
    assert (
        "missing_comparison" in missing["limitations"]
        and "change" not in missing["result"]
    )


def test_review_never_auto_adopts_and_new_counter_blocks_existing_claim(client, db):
    binding = numeric_source(client)
    a, _ = batch(client, binding, 1, [8, 9])
    b, _ = batch(client, binding, 3, [6, 8])
    c, _ = batch(client, binding, 5, [1, 2])
    first = reserve_claim(client, a, b)
    assert first["verdict"] == "inconclusive" and first["independentWindows"] == 0
    pending = issue(client, [member(first)])
    assert finding(client, pending)["status"] == "pending"
    tested = assess(client, first, b)
    assert tested["verdict"] == "supported" and tested["independence"] == "isolated"
    assert tested["independentWindows"] == 1 and tested["observedGroups"] == 4
    assert (
        tested["claimRef"] == first["claimRef"]
        and tested["assessmentRef"] != first["assessmentRef"]
    )
    assert finding(client, pending)["status"] == "pending"
    assert assess(client, first, b, 409)["reason"] == "version_conflict"
    repeated = assess(client, tested, a)
    assert repeated["verdict"] == "supported" and repeated["independence"] == "repeat"
    assert repeated["independentWindows"] == 1 and repeated["observedGroups"] == 4
    confirmed = issue(client, [member(tested)], pending)
    assert (
        finding(client, confirmed)["claims"][0]["assessmentRef"]
        == tested["assessmentRef"]
    )
    assert finding(client, pending)["status"] == "historical"
    assert issue(client, [member(tested)], pending, 409)["reason"] == "version_conflict"
    assert issue(client, [member(tested)], status=409)["reason"] == "version_conflict"
    assert (
        issue(client, [member(tested)], confirmed, 409)["reason"] == "unchanged_version"
    )
    challenge = assess(client, repeated, c)
    assert challenge["verdict"] == "refuted" and challenge["evidenceRole"] == "counter"
    stopped = finding(client, confirmed)
    assert (
        stopped["status"] == "review_required"
        and "judgment" not in stopped["claims"][0]
    )
    assert (
        issue(client, [member(repeated)], confirmed, 409)["reason"]
        == "judgment_inapplicable"
    )
    withdrawn = call(
        client,
        f"findings/{confirmed['findingRef']}/revisions",
        {
            "previous": 2,
            "decision": "withdraw",
            "basis": "reviewed",
        },
        201,
    )
    assert finding(client, withdrawn)["status"] == "withdrawn"
    assert finding(client, confirmed)["status"] == "withdrawn"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM analytics.finding").fetchone() == (1,)
        assert tx.execute(
            "SELECT count(*) FROM analytics.finding_revision"
        ).fetchone() == (3,)
        assert tx.execute("SELECT count(*) FROM analytics.assessment").fetchone() == (
            4,
        )
        assert tx.execute(
            """SELECT count(*) FROM analytics.evidence_origin o
               JOIN analytics.finding_claim c ON c.assessment_id=o.assessment_id
               WHERE o.submission_id=%s AND c.revision=2""",
            (b["target"]["ref"],),
        ).fetchone() == (1,)


@pytest.mark.parametrize("condition", ["same", "overlap", "seen", "copy", "incomplete"])
def test_copied_seen_and_partial_observations_do_not_confirm(client, condition):
    binding = numeric_source(client)
    initial, _ = batch(client, binding, 1, [7, 9])
    if condition == "same":
        other = initial
    elif condition == "overlap":
        other, _ = batch(client, binding, 1, [7, 9])
    elif condition == "incomplete":
        other, _ = batch(
            client,
            binding,
            3,
            [8, 9],
            expected=3,
            permissions=access([["id"], ["x"]]) | {"allowPartial": True},
        )
    else:
        other, _ = batch(client, binding, 3, [8, 9])
        analyze(client, other)
        if condition == "copy":
            other, _ = load(
                client,
                binding,
                [{"id": 4, "x": "9.00"}, {"id": 3, "x": "8.0"}],
            )
    first = reserve_claim(client, initial, other)
    checked = assess(client, first, other)
    assert checked["verdict"] == "inconclusive" and checked["missingEvidence"]
    assert (
        checked["independence"]
        == {
            "same": "repeat",
            "overlap": "overlap",
            "seen": "unproven",
            "copy": "unproven",
            "incomplete": "unproven",
        }[condition]
    )
    assert checked["observedGroups"] == 2 and checked["independentWindows"] == 0


@pytest.mark.parametrize(
    ("text", "with_media", "independence"),
    [
        ("id", True, "unproven"),
        ("id", False, "unproven"),
        ("label", True, "unproven"),
        ("label", False, "isolated"),
    ],
)
def test_searched_copy_cannot_confirm_as_independent(
    client, text, with_media, independence
):
    binding = source(
        client,
        {
            "id": TEXT,
            "label": TEXT,
            "asset": TEXT,
            "x": {"value": INT["value"] | {"dimension": "duration", "unit": "ms"}},
            "end": INT,
        },
        ["search", "analyze"],
        key=[["id"]],
    )

    def row(key, value):
        return {"id": key, "label": "held", "asset": "v1", "x": value, "end": 20}

    rows = [row("held1", 8), row("held2", 9)]
    visible = [[text]]
    query = {"kind": "search", "text": [text], "query": "held", "match": "substring"}
    if with_media:
        visible.extend([["asset"], ["x"], ["end"]])
        query["media"] = {
            "kind": "audio",
            "asset": ["asset"],
            "startMs": ["x"],
            "endMs": ["end"],
        }
    prior, _ = load(client, binding, rows, permissions=access(visible))
    hits = call(client, "queries", query | {"inputs": [prior]})["result"]
    assert [hit["text"] for hit in hits] == [item[text] for item in rows]
    if with_media:
        assert [hit["location"]["media"]["start"] for hit in hits] == [8, 9]
    screen, _ = load(client, binding, [row("a1", 7), row("a2", 8)])
    copy, _ = load(client, binding, rows[::-1])
    claim = reserve_claim(client, screen, copy)
    result = assess(client, claim, copy)
    assert result["independence"] == independence
    assert result["independentWindows"] == int(independence == "isolated")
    assert result["verdict"] == (
        "supported" if independence == "isolated" else "inconclusive"
    )


def test_concurrent_confirmations_cannot_reuse_one_holdout(client, monkeypatch):
    binding = numeric_source(client)
    original, _ = batch(client, binding, 1, [8, 9])
    other, _ = batch(client, binding, 3, [10, 9])
    first = reserve_claim(client, original, other)
    second = reserve_claim(client, original, other, RULE | {"threshold": "6"})
    barrier = Barrier(2, timeout=6)
    unseen = analytics._unseen

    def together(tx, ctx, submission):
        result = unseen(tx, ctx, submission)
        barrier.wait()
        return result

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(analytics, "_unseen", together)
        tests = [pool.submit(assess, client, claim, other) for claim in (first, second)]
        replies = [task.result(timeout=12) for task in tests]
    assert sorted(r["independence"] for r in replies) == ["isolated", "unproven"]
    assert sum(r["independentWindows"] for r in replies) == 1

    next_screen, _ = batch(client, binding, 6, [8, 9])
    reused, _ = batch(client, binding, 4, [11, 13])
    later = reserve_claim(client, next_screen, reused)
    assert assess(client, later, reused)["independence"] == "unproven"


def test_seen_counter_can_challenge_but_not_confirm(client):
    binding = numeric_source(client)
    initial, _ = batch(client, binding, 1, [8, 9])
    counter, _ = batch(client, binding, 3, [1, 2])
    analyze(client, counter)
    first = reserve_claim(client, initial, counter)
    judged = assess(client, first, counter)
    assert judged["verdict"] == "refuted" and judged["independentWindows"] == 0
    assert judged["independence"] == "unproven"


def test_exact_claim_pair_scope_and_permission_rechecked_on_read(client):
    binding = numeric_source(client)
    item, permission = batch(client, binding, 10, [1, 7, 9])
    original = analyze(client, item, criterion=RULE)
    same = analyze(client, item, criterion=RULE | {"threshold": "5"})
    assert (
        original["claimRef"] == same["claimRef"]
        and original["questionRef"] == same["questionRef"]
    )
    assert same["assessmentRef"] != original["assessmentRef"]
    second = analyze(client, item, criterion=RULE | {"threshold": "9"})
    assert (
        second["questionRef"] == same["questionRef"]
        and second["claimRef"] != same["claimRef"]
    )
    assert (
        issue(
            client,
            [member(original) | {"assessmentRef": second["assessmentRef"]}],
            status=409,
        )["reason"]
        == "judgment_inapplicable"
    )
    issue(client, [member(original, False)], status=422)
    issue(client, [member(original), member(same)], status=422)
    issue(client, [member(second)], status=409)
    issued = issue(client, [member(original), member(second, False)])
    entry = finding(client, issued)
    assert entry["status"] == "active"
    assert sum("judgment" in part for part in entry["claims"]) == 1
    issue(client, [member(original, False), member(second)], issued, status=409)
    assert finding(client, issued, status=403, token="viewer")["reason"] == "forbidden"
    assert finding(client, issued, status=403, domain="B")["reason"] == "forbidden"
    assert (
        call(client, f"claims/{uuid4()}/assessments", {"previous": str(uuid4())}, 404)[
            "reason"
        ]
        == "not_found"
    )
    g.change(client, permission, access([["id"], ["x"]]) | {"positions": [0, 1]})
    assert finding(client, issued, status=404)["reason"] == "not_found"
    assert assess(client, same, status=404)["reason"] == "not_found"
