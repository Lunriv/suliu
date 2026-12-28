"""不同采用和质量证据按同一数据集分区定位，保留真实观测口径。"""

from . import test_quality as q
from .test_adoption import adopt, change, create, part, permit, setup, submit_values
from .test_governance import grant
from .test_service import get

base_db, db, client = q.base_db, q.db, q.client


def review(api, dataset, **params):
    return get(
        api, f"datasets/{dataset}/changes", token="viewer", purpose="govern", **params
    )


def test_freshness_and_quality_compare_only_matching_population_and_scope(client, db):
    binding, model = setup(client, db)
    dataset, base = create(
        client, model, rules={"quality": q.TEST}, partitions=["x", "y"]
    )
    one, two, three = (submit_values(client, binding, s) for s in ("ab", "aa", "aaa"))
    y = submit_values(client, binding, "a")
    for ref in (one, two, three, y):
        permit(client, ref, dataset)
    x = base | {"scopeKey": "x"}
    first = adopt(client, dataset, x, part(one))
    other = adopt(client, dataset, base | {"scopeKey": "y"}, part(y))
    second = adopt(
        client, dataset, x | {"expectedSelection": first["selection"]}, part(two)
    )
    q.authorize(client)
    review(client, dataset, scopeKey="x", status=404)
    grant(
        client,
        "dataset",
        dataset,
        {"actions": ["verify_quality"]},
        token="viewer",
        purpose="govern",
    )
    head = review(client, dataset, scopeKey="x")
    assert (
        head["qualityComparable"]
        and head["memberDelta"] == 0
        and not head["modelChanged"]
    )
    assert "impact" not in head and "refreshed" not in head
    assert head["current"]["selection"] == second["selection"]
    assert head["previous"]["selection"] == first["selection"]
    assert head["current"]["quality"]["observation"]["passed"] == 2
    assert head["previous"]["quality"]["observation"]["failed"] == 1
    assert head["current"]["oldestReceipt"] == head["current"]["newestReceipt"]
    assert (
        head["current"]["newestReceipt"] <= head["current"]["adoptedAt"] <= head["asOf"]
    )
    earlier = review(client, dataset, selection=first["selection"])
    assert earlier["previous"] is None and earlier["memberDelta"] is None
    review(client, dataset, scopeKey="x", previous=other["selection"], status=404)
    review(
        client,
        dataset,
        selection=first["selection"],
        previous=second["selection"],
        status=404,
    )
    review(client, dataset, scopeKey="y", selection=first["selection"], status=404)
    third = adopt(
        client, dataset, x | {"expectedSelection": second["selection"]}, part(three)
    )
    diff = review(client, dataset, scopeKey="x")
    assert diff["memberDelta"] == 1 and not diff["qualityComparable"]
    updated = change(
        client, dataset, base, {"quality": q.TEST | {"minimumPercent": 60}}
    )
    adopt(
        client,
        dataset,
        updated | {"scopeKey": "x", "expectedSelection": third["selection"]},
        part(three),
    )
    latest = review(client, dataset, scopeKey="x")
    assert latest["memberDelta"] == 0 and not latest["qualityComparable"]
    assert (
        review(client, dataset, selection=second["selection"])["current"]
        == head["current"]
    )
    assert "inspect_changes" in {
        op["operation"]
        for op in get(client, "capabilities", token="viewer", purpose="govern")[
            "operations"
        ]
    }


def test_no_rule_is_not_a_quality_verdict(client, db):
    binding, model = setup(client, db)
    dataset, base = create(client, model)
    one = submit_values(client, binding, "a")
    permit(client, one, dataset)
    adopt(client, dataset, base, part(one))
    grant(
        client,
        "dataset",
        dataset,
        {"actions": ["verify_quality"]},
        token="viewer",
        purpose="govern",
    )
    review(client, dataset, status=403)
    q.authorize(client)
    head = review(client, dataset)
    assert head["current"]["members"] == 1
    assert head["current"]["quality"] is None and head["current"]["verdict"] is None
    assert not head["qualityComparable"]
