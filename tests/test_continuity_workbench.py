"""在真实工作台和受权接口间核对连续接收、采用变化与维护运行。"""

from . import test_quality as q
from . import test_runtime_inputs as inputs
from . import test_runtime_maintenance as m
from . import test_source_progress as progress
from .test_calculation_browser import browser

base_db, db, client = m.base_db, m.db, m.client


def test_partition_progress_from_submitted_segment(client, db):
    binding = m.g.setup_source(client, descriptor=m.a.MODEL)
    source = binding["source"]
    m.g.grant(
        client, "source", source, {"actions": ["submit", "inspect_source_progress"]}
    )

    def cursor(pos):
        return [f"时刻 {pos}", f"{pos:04}"]

    for position in range(2, 10):
        progress.deliver(
            client,
            binding,
            f"item-{position}",
            str(2**53 + position),
            str(2**53 + position + 1),
            segment={
                "mode": "cursor",
                "before": cursor(position),
                "after": cursor(position + 1),
            },
        )
    result = browser(
        db.settings,
        script="progress",
        source=source,
        binding=binding["bindingRevision"],
    )
    state = progress.report(client, binding)
    assert state["resumeCursor"] == cursor(1)
    assert state["items"][-1]["submission"] == result["submission"]
    assert state["items"][-1]["state"] == "confirmed"


def test_partition_changes_compare_compatible_quality_and_trace_selection(client, db):
    binding, model = m.a.setup(client, db)
    dataset, base = m.a.create(
        client, model, rules={"quality": q.TEST}, partitions=["x", "y"]
    )
    candidate = base | {"scopeKey": "x"}
    history = []
    for values in ("ab", "aa", "aaa"):
        ref = m.a.submit_values(client, binding, values)
        m.a.permit(client, ref, dataset)
        receipt = m.a.adopt(client, dataset, candidate, m.a.part(ref))
        candidate["expectedSelection"] = receipt["selection"]
        history.append(receipt)
    q.authorize(client)
    m.g.grant(
        client,
        "dataset",
        dataset,
        {"actions": ["verify_quality"]},
        token="viewer",
        purpose="govern",
    )
    result = browser(
        db.settings,
        script="dataset-changes",
        token="viewer",
        purpose="govern",
        dataset=dataset,
        current=history[1]["selection"],
        prior=history[0]["selection"],
    )
    assert result["basis"] == history[1]["content"]


def test_maintenance_preview_continue_and_compare_independent_delivery(client, db):
    decimal = {"type": "decimal", "precision": 24, "scale": 3}
    model = m.a.MODEL | {"fields": {"v": {"value": decimal}}}
    binding, revision = m.a.setup(client, db, descriptor=model)
    dataset, target = m.a.create(
        client, revision, partitions=["shard.one", "shard.two"]
    )
    values = ["9007199254740993.000", "9007199254740993.000", "9007199254740993.001"]
    ref, _ = m.source(client, binding, dataset, values)
    m.authorize(client, db)
    budget = m.budgets.create_budget(client, kind="evaluation", maxConcurrency=None)
    result = browser(
        db.settings,
        script="maintenance",
        ref=ref,
        dataset=dataset,
        requirement=target["requirement"],
        expires=m.work.expiry(),
    )
    assert sorted(result["values"]) == values
    assert len(set(result["claims"])) == 2 and len(set(result["results"])) == 2
    assert m.budgets.balance(client, budget)["settled"] == "2"
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM runtime.task").fetchone()[0] == 2
        assert tx.execute("SELECT count(*) FROM runtime.run").fetchone()[0] == 3
        assert tx.execute("SELECT count(*) FROM storage.adoption").fetchone()[0] == 1
        assert tx.execute("SELECT count(*) FROM service.selection").fetchone()[0] == 0
        pairs = tx.execute(
            "SELECT delivery_id::text, result_id::text FROM service.delivery_input"
        ).fetchall()
        assert sorted(pairs) == sorted(
            zip(result["claims"], result["results"], strict=True)
        )


def test_affected_and_refreshed_work_without_quality_observations(client, db):
    body, replace, _, _ = inputs.chain(client, db, nested=False)
    dataset = body["evaluation"]["inputs"][0]["target"]["ref"]

    def update(action, permissions, target=None):
        with db.transaction() as tx:
            ((prior,),) = tx.execute(
                """SELECT id FROM governance.grant_record WHERE subject='user'
                AND closed_at IS NULL AND permissions->'actions' ? %s
                AND dataset_id IS NOT DISTINCT FROM %s""",
                (action, target),
            ).fetchall()
        m.g.change(client, str(prior), None)
        m.g.grant(client, "dataset" if target else "domain", target, permissions)

    update(
        "adopt",
        {
            "actions": ["adopt", "verify_delivery", "verify_quality"],
            "read": [["v"]],
            "project": [["v"]],
            "expression": [["v"]],
            "describe": [["v"]],
            "disclose": [["v"]],
            "count": True,
            "recipient": "user",
        },
        dataset,
    )
    update("inspect_work", {"actions": [*m.work.RIGHTS, "trace"]})
    first = m.launch(client, body)
    replace(["u", "z", "a"])
    for updated in (False, True):
        if updated:
            state = m.continue_with(client, first, body)
            update("inspect_work", {"actions": ["inspect_work", "trace"]})
        else:
            state = first
        result = browser(
            db.settings,
            script="impact",
            dataset=dataset,
            run=state["runRef"],
            updated=updated,
        )
        assert result["impact"] == {
            "taskRef": state["taskRef"],
            "runRef": state["runRef"],
            "port": "copy",
        }
