"""01B 公开登记与采用。使用真实的提交、授权、判断和关联约束。"""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from suliu import datasets, storage
from suliu.governance.quality import Observation, QualityRule
from suliu.governance.records import record_restriction
from suliu.model.registry import resolve_model

from . import test_governance as g
from .test_postgres import running_server
from .test_registry import A, post
from .test_service import get, known, query, service_app
from .test_sources import register, submit

base_db = g.db
client = g.client
MODEL = {
    "grain": "entry",
    "ordered": False,
    "fields": {"v": {"value": {"type": "text"}}},
}
PERMIT = {"actions": ["process", "assess"], "read": [["v"]]}


@pytest.fixture
def db(base_db):
    base_db.settings = base_db.settings.model_copy(update={"max_members": 12})
    return base_db


def setup(client, db, descriptor=MODEL):
    binding = g.setup_source(client, descriptor=descriptor)
    with db.transaction() as tx:
        model = resolve_model(tx, A, revision=UUID(binding["contractRevision"]))
    revision = str(model.revision)
    g.grant(client, "domain", None, {"actions": ["register_dataset", "issue_quality"]})
    g.grant(client, "revision", revision, {"actions": ["bind", "compare"]})
    return binding, revision


def create(client, revision, key="X", rules=None, partitions=()):
    response = post(
        client,
        "datasets",
        {
            "purpose": "use",
            "namespace": "n",
            "stableKey": key,
            "modelRevision": revision,
            "requirements": rules or {},
            "partitions": partitions,
        },
        token="user",
        status=201,
    )
    ref = response["dataset"]
    g.grant(client, "dataset", ref, {"actions": ["adopt", "manage_dataset"]})
    return ref, {
        "requirement": response["requirement"],
        "modelRevision": revision,
        "expectedSelection": None,
        "basis": "verified",
    }


def change(client, ref, candidate, rules):
    result = post(
        client,
        f"targets/{ref}/changes",
        {
            "purpose": "use",
            "kind": "dataset",
            "action": "replace_requirements",
            "expectedRequirement": candidate["requirement"],
            "requirements": rules,
        },
        token="user",
    )
    return candidate | {"requirement": result["requirement"]}


def submit_values(client, binding, values):
    return submit(client, binding, [{"v": v} for v in values], count=len(values))[
        "submission"
    ]


def permit(client, submission, *targets, combine=True, **extra):
    return g.grant(
        client,
        "submission",
        submission,
        PERMIT
        | {"includeIn": targets, "combineIn": targets if combine else []}
        | extra,
    )["grant"]


def part(ref, n=0, positions=None):
    return {"role": "input", "ordinal": n, "submission": ref, "positions": positions}


def adopt(client, ref, candidate, *parts, status=201):
    return post(
        client,
        f"datasets/{ref}/adoptions",
        {"purpose": "use", "candidate": candidate | {"parts": parts}},
        token="user",
        status=status,
    )


def test_multi_source_and_reverse(client, db):
    binding, model = setup(client, db)
    second = register(client, {"revision": binding["contractRevision"]}, key="second")
    g.grant(
        client,
        "source",
        second["source"],
        {"actions": ["submit"]},
        token="owner",
        purpose="send",
    )
    s = submit_values(client, binding, "abc")
    t = submit_values(client, second, "bd")
    x, base = create(client, model)
    y, other = create(client, model, "Y")
    caps = get(client, "capabilities")
    assert {"register_dataset", "adopt", "manage_dataset"} <= {
        o["operation"] for o in caps["operations"]
    }
    first = permit(client, s, x, y)
    old = permit(client, t, x, combine=False)
    parts = [part(s, 0, [0, 1]), part(t, 1)]
    adopt(client, x, base, *parts, status=404)
    g.change(client, old, None)
    second_grant = permit(client, t, x)
    result = adopt(client, x, base, *parts)
    assert result["memberCount"] == 4 and result["judgment"] is None
    subset = adopt(client, y, other, part(s, 0, [1]))
    with db.transaction() as tx:
        ids = tx.execute(
            "SELECT details->'sources' FROM governance.audit WHERE id=%s",
            (result["decision"],),
        ).fetchone()[0]
        assert ids == {s: first, t: second_grant}
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
        content = UUID(result["content"])
        left, right = storage.composition(tx, content)
        target = storage.dataset(tx, A, UUID(x))
        assert (
            storage.selected_parts(tx, target, "")
            == storage.selected_parts(tx, target, "", content)
            == (content, (left, right))
        )
        assert left.positions == (0, 1) and right.positions == (0, 1)
        assert left.submission != right.submission
        assert next(storage.destinations(tx, UUID(t)))[4] == range(2, 4)
        destinations = list(storage.destinations(tx, UUID(s)))
        assert {d[1] for d in destinations} == {content, UUID(subset["content"])}
        assert storage.unselected(tx, UUID(s), 3) == (2,)
        assert storage.unselected(tx, UUID(s), 3, [UUID(subset["content"])]) == (0, 2)
        assert len(list(storage.destinations(tx, UUID(s), [content]))) == 1
        record_restriction(
            tx, g.ctx(), UUID(t), basis="withdraw", position=1, path=("v",)
        )
    adopt(
        client, x, base | {"expectedSelection": result["selection"]}, *parts, status=404
    )
    adopt(
        client, y, other | {"expectedSelection": subset["selection"]}, part(s, 0, [0])
    )
    query(client, known(s, ("v",)), 404)
    assert not get(client, "catalog")["items"]


def test_selection_conflict_rollback_and_return(client, db):
    binding, model = setup(client, db)
    s = submit_values(client, binding, "ab")
    x, base = create(client, model)
    y, other = create(client, model, "Y")
    permit(client, s, x, y)
    initial = adopt(client, x, base, part(s, positions=[1, 0]))
    path = f"/api/v1/datasets/{x}/adoptions"
    candidate = base | {"expectedSelection": initial["selection"]}

    def race(i):
        return client.post(
            path,
            headers={"Authorization": "Bearer user"},
            json={
                "purpose": "use",
                "domain": "A",
                "scope": ["batch"],
                "candidate": candidate | {"parts": [part(s, positions=[i])]},
            },
        )

    with ThreadPoolExecutor(2) as pool:
        results = sorted(pool.map(race, [0, 1]), key=lambda r: r.status_code)
    assert [r.status_code for r in results] == [201, 409]
    assert results[1].json()["reason"] == "selection_conflict"
    old = {"content": initial["content"]}
    assert adopt(client, y, other | old, status=409)["reason"] == "content_conflict"
    returned = adopt(
        client, x, base | old | {"expectedSelection": results[0].json()["selection"]}
    )
    assert (
        returned["content"] == initial["content"]
        and returned["selection"] != initial["selection"]
    )
    adopt(client, x, candidate, part(s), status=409)
    with db.transaction() as tx:
        assert storage.composition(tx, UUID(initial["content"]))[0].positions == (1, 0)
        assert storage.current_selections(tx, UUID(x))[""] == (
            UUID(returned["selection"]),
            UUID(initial["content"]),
            3,
        )
        assert tx.execute("SELECT count(*) FROM storage.revision").fetchone() == (2,)
        assert tx.execute("SELECT count(*) FROM storage.source_part").fetchone() == (2,)


def test_quality_change_and_retention(client, db):
    binding, model = setup(client, db)
    s = submit_values(client, binding, "ab")
    rule = {
        "quality": {
            "purpose": "use",
            "expected": 2,
            "predicate": {"path": ["v"], "value": "a"},
            "minimumPercent": 50,
        }
    }
    x, base = create(client, model, rules=rule)
    permit(client, s, x)
    result = adopt(client, x, base, part(s))
    candidate = base | {"expectedSelection": result["selection"]}
    changed = change(
        client, x, candidate, {"quality": rule["quality"] | {"minimumPercent": 80}}
    )
    assert (
        adopt(client, x, candidate, part(s), status=409)["reason"]
        == "requirement_conflict"
    )
    assert adopt(client, x, changed, part(s), status=409)["reason"] == "quality_failed"
    future = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
    changed = change(client, x, changed, {"retainUntil": future})
    assert (
        adopt(client, x, changed, part(s), status=409)["reason"]
        == "independent_copy_required"
    )
    with db.transaction() as tx:
        row = tx.execute("SELECT observation FROM governance.judgment").fetchall()
        assert len(row) == 1 and row[0][0]["passed"] == 1 and row[0][0]["failed"] == 1
        assert storage.current_selections(tx, UUID(x))[""][0] == UUID(
            result["selection"]
        )
        assert tx.execute("SELECT count(*) FROM storage.revision").fetchone() == (1,)


def test_change_after_observation(client, db, monkeypatch):
    binding, model = setup(client, db)
    s = submit_values(client, binding, "ab")
    x, base = create(
        client, model, rules={"quality": {"purpose": "use", "expected": 2}}
    )
    permit(
        client,
        s,
        x,
        referenceUntil=(datetime.now(UTC) + timedelta(minutes=45)).isoformat(),
    )
    observe = datasets.observe
    rules = {
        "quality": {"purpose": "use", "expected": 1},
        "retainUntil": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    changed = {}

    def change_after(*args):
        counts = observe(*args)
        changed.update(change(client, x, base, rules))
        return counts

    with monkeypatch.context() as patch:
        patch.setattr(datasets, "observe", change_after)
        assert (
            adopt(client, x, base, part(s), status=409)["reason"]
            == "requirement_conflict"
        )
    assert (
        adopt(client, x, changed, part(s), status=409)["reason"]
        == "control_count_mismatch"
    )
    with db.transaction() as tx:
        for query_text in (
            "SELECT count(*) FROM storage.revision",
            "SELECT count(*) FROM storage.source_part",
            "SELECT count(*) FROM governance.judgment",
            "SELECT count(*) FROM storage.adoption",
        ):
            assert tx.execute(query_text).fetchone() == (0,)
    assert adopt(client, x, changed, part(s, positions=[1]))["memberCount"] == 1


def test_denied_second_source_and_rollback_after_writes(client, db):
    binding, model = setup(client, db)
    s, t = [submit_values(client, binding, name) for name in ("abc", "de")]
    x, base = create(client, model, rules={"quality": {"purpose": "use"}})
    permit(client, s, x)
    denied = permit(client, t, x, actions=["process"])
    parts = [part(s, 0, [1]), part(t, 1)]
    adopt(client, x, base, *parts, status=404)
    g.change(client, denied, None)
    permit(client, t, x)

    def reject(_):
        raise ValueError("receipt rejected")

    candidate = datasets.Candidate.model_validate(base | {"parts": parts})
    with pytest.raises(ValueError, match="receipt rejected"):
        datasets.Datasets(db, g.ctx(), reject).adopt(UUID(x), candidate)
    with db.transaction() as tx:
        assert storage.current_selections(tx, UUID(x)) == {}
        assert not list(storage.destinations(tx, UUID(t)))
        assert tx.execute("SELECT count(*) FROM governance.judgment").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM storage.revision").fetchone() == (0,)
        assert tx.execute("SELECT count(*) FROM ingestion.submission").fetchone() == (
            2,
        )
    assert adopt(client, x, base, *parts)["memberCount"] == 3


def test_partial_position_and_partitions(client, db):
    binding, model = setup(client, db)
    s = submit_values(client, binding, ["a", 3, "c"])
    x, base = create(client, model, partitions=["north", "south"])
    permit(client, s, x, allowPartial=True)
    first = base | {"scopeKey": "north"}
    assert (
        adopt(client, x, first, part(s, positions=[0]), status=409)["reason"]
        == "incomplete_batch"
    )
    first = change(client, x, first, {"allowPartial": True})
    assert adopt(client, x, first, part(s, positions=[0]))["coverage"] == "partial"
    second = first | {"scopeKey": "south"}
    assert (
        adopt(client, x, second, part(s, positions=[0]), status=409)["reason"]
        == "scope_conflict"
    )
    assert (
        adopt(client, x, second, part(s, positions=[1]), status=409)["reason"]
        == "selection_not_admitted"
    )
    adopt(client, x, second, part(s, positions=[2]))
    with db.transaction() as tx:
        assert set(storage.current_selections(tx, UUID(x))) == {"north", "south"}


def test_key_and_order_across_batches(client, db):
    binding, model = setup(client, db, MODEL | {"key": [["v"]], "ordered": True})
    x, base = create(client, model)
    s, t = [submit_values(client, binding, values) for values in ("ab", "bc")]
    for ref in (s, t):
        permit(client, ref, x)
    assert (
        adopt(client, x, base, part(s), part(t, 1), status=409)["reason"]
        == "order_unproven"
    )
    changed = change(client, x, base, {"orderedParts": True})
    assert (
        adopt(client, x, changed, part(s), part(t, 1), status=409)["reason"]
        == "duplicate_key"
    )
    assert adopt(client, x, changed, part(s), part(t, 1, [1]))["memberCount"] == 3


def test_evidence_bounds():
    obs = Observation(total=10, passed=6, failed=1, unknown=1, unchecked=2)
    strict = QualityRule(purpose="use", minimum_percent=60)
    assert obs.verdict(strict, "use", datetime.now(UTC)) == "insufficient_evidence"
    for threshold, expected in [
        (60, "passed"),
        (80, "insufficient_evidence"),
        (95, "quality_failed"),
    ]:
        rule = QualityRule(
            purpose="use", minimum_percent=threshold, accept_lower_bound=True
        )
        assert obs.verdict(rule, "use", datetime.now(UTC)) == expected


def test_workbench_adoption(db):
    with running_server(db.settings, service_app) as api:
        binding, model = setup(api, db)
        target, base = create(api, model)
        refs = [submit_values(api, binding, values) for values in ("abc", "bd")]
        for ref in refs:
            permit(api, ref, target)
        root = Path(__file__).parents[1]
        run = subprocess.run(
            ["node", str(root / "workbench/tests/adoption.cjs")],
            check=False,
            text=True,
            encoding="utf8",
            capture_output=True,
            input=json.dumps(
                {
                    "base": str(api.base_url).rstrip("/"),
                    "model": model,
                    "target": target,
                    "requirement": base["requirement"],
                    "submissions": refs,
                }
            ),
            timeout=80,
        )
        assert run.returncode == 0, run.stderr
        _, _, content, selection = json.loads(run.stdout)
    with db.transaction() as tx:
        assert storage.current_selections(tx, UUID(target))[""][:2] == (
            UUID(selection),
            UUID(content),
        )
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)


def test_limits_hidden_filter_and_explicit_grant(client, db):
    binding, model = setup(client, db)
    ref = submit_values(client, binding, "abc")
    target, base = create(client, model)
    old = g.grant(client, "submission", ref, {"read": [["v"]], "project": [["v"]]})[
        "grant"
    ]
    adopt(client, target, base, part(ref), status=404)
    g.change(client, old, None)
    limited = permit(
        client,
        ref,
        target,
        positions=[0, 1],
        maxMembers=2,
        internal=[{"path": ["v"], "value": "a"}],
    )
    adopt(client, target, base, part(ref, positions=[2]), status=404)
    adopt(
        client, target, base, part(ref, positions=[0, 0]), part(ref, 1, [0]), status=404
    )
    assert (
        adopt(client, target, base, part(ref, positions=[0, 1]), status=409)["reason"]
        == "selection_not_admitted"
    )
    result = adopt(client, target, base, part(ref, positions=[0]))
    g.change(client, limited, None)
    adopt(
        client,
        target,
        base | {"expectedSelection": result["selection"], "content": result["content"]},
        status=404,
    )


def test_comparison_and_unknown_quality(client, db):
    descriptor = {
        "grain": "entry",
        "ordered": False,
        "fields": {"v": {"required": False, "value": {"type": "text"}}},
    }
    binding, model = setup(client, db, descriptor)
    report = post(
        client,
        f"revisions/{model}/comparisons",
        {
            "purpose": "use",
            "readerRevision": model,
            "detailed": True,
            "operations": [{"action": "read"}, {"action": "range", "path": ["v"]}],
        },
        token="user",
    )
    assert [op["status"] for op in report] == ["satisfied", "conflict"]
    ref = submit(client, binding, [{"v": "a"}, {}], count=2)["submission"]
    rule = {"quality": {"purpose": "use", "predicate": {"path": ["v"], "value": "a"}}}
    target, base = create(client, model, rules=rule)
    permit(client, ref, target)
    assert (
        adopt(client, target, base, part(ref), status=409)["reason"]
        == "insufficient_evidence"
    )
    assert (
        adopt(client, target, base, part(ref, positions=[]), status=409)["reason"]
        == "empty_not_allowed"
    )
    changed = change(
        client, target, base, {"quality": {"purpose": "use", "allowEmpty": True}}
    )
    assert adopt(client, target, changed, part(ref, positions=[]))["memberCount"] == 0
