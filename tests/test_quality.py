"""04.2 只复用有对应且仍适用的观察，不挪用批准。"""

import json
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from suliu import datasets, storage
from suliu.database import Session
from suliu.governance.quality import (
    Change,
    Evidence,
    Observation,
    QualityRule,
    assess_quality,
)
from suliu.model.descriptor import DataDescriptor

from . import test_adoption as a
from . import test_corrections as c
from . import test_evolution as e
from . import test_governance as g
from .test_lineage import authorize, stop
from .test_service import get
from .test_sources import submit

base_db = a.base_db
db = a.db
client = g.client
TEST = {
    "purpose": "use",
    "predicate": {"path": ["v"], "value": "a"},
    "minimumPercent": 50,
}


def proof(db, result):
    with db.transaction() as tx:
        return tx.execute(
            "SELECT observation FROM governance.judgment WHERE id=%s",
            (result["judgment"],),
        ).fetchone()[0]


def reads(monkeypatch):
    calls = []
    original = Session.execute

    def record(self, query, params=None):
        if "storage.member " in str(query):
            calls.append(params)
        return original(self, query, params)

    monkeypatch.setattr(Session, "execute", record)
    return calls


def test_threshold_subset_append_and_withdrawal(client, db, monkeypatch):
    binding, model = a.setup(client, db)
    s = a.submit_values(client, binding, "aba")
    t = a.submit_values(client, binding, "b")
    x, base = a.create(client, model, rules={"quality": TEST})
    for ref in (s, t):
        a.permit(client, ref, x)
    first = a.adopt(client, x, base, a.part(s))
    assert proof(db, first)["exceptions"] == {"failed": [1]}
    calls = reads(monkeypatch)
    base = a.change(
        client,
        x,
        base | {"expectedSelection": first["selection"]},
        {"quality": TEST | {"minimumPercent": 67}},
    )
    assert a.adopt(client, x, base, a.part(s), status=409)["reason"] == "quality_failed"
    base = a.change(client, x, base, {"quality": TEST | {"minimumPercent": 40}})
    second = a.adopt(client, x, base | {"content": first["content"]})
    assert second["judgment"] != first["judgment"]
    assert proof(db, second)["evidence_ref"] == first["judgment"]
    assert calls == []
    base |= {"expectedSelection": second["selection"]}
    subset = a.adopt(client, x, base, a.part(s, positions=[2, 0]))
    obs = proof(db, subset)
    assert (obs["total"], obs["passed"], obs["rechecked"]) == (2, 2, 0)
    assert not calls
    mixed = a.adopt(
        client,
        x,
        base | {"expectedSelection": subset["selection"]},
        a.part(s, positions=[0, 2]),
        a.part(t, 1),
    )
    obs = proof(db, mixed)
    assert (obs["passed"], obs["failed"], obs["rechecked"]) == (2, 1, 1)
    assert len(calls) == 1 and calls[0]["rows0"] == [0] and "rows1" not in calls[0]
    authorize(client)
    stop(client, s, {"path": ["v"]})
    a.adopt(
        client,
        x,
        base | {"expectedSelection": mixed["selection"], "content": mixed["content"]},
        status=404,
    )
    assert len(calls) == 1


def test_membership_and_semantic_invalidation():
    now = datetime.now(UTC)
    obs = Observation(total=10, passed=6, failed=1, unknown=1, unchecked=2)
    assert obs.rates() == {"checked": 0.8, "decidable": 0.7, "lower": 0.6, "upper": 0.9}
    assert obs.model_copy(update={"total": None}).rates() is None
    assert (
        Observation(total=0, passed=0, failed=0, unknown=0, unchecked=0).rates() is None
    )
    rule = QualityRule.model_validate(TEST)
    schema = DataDescriptor.model_validate(a.MODEL)
    old = Evidence(
        uuid4(),
        uuid4(),
        rule,
        schema,
        2,
        {
            "total": 2,
            "passed": 1,
            "failed": 1,
            "unknown": 0,
            "unchecked": 0,
            "exceptions": {"failed": [1]},
        },
        {},
        None,
    )
    changes = [Change(0), Change(1)]

    def plan(before=old, method=rule, model=schema):
        return assess_quality(before, method, model, changes, now)

    assert not plan().inspect
    assert plan().finish([]).verdict(rule, "use", now) == "passed"
    legacy = replace(
        old, observation={k: v for k, v in old.observation.items() if k != "exceptions"}
    )
    original = plan(legacy).finish([])
    assert original.reference == str(old.judgment) and original.observation.failed == 1
    assert "exceptions" not in original.evidence(rule)
    assert assess_quality(legacy, rule, schema, [Change(0)], now).inspect == {
        0: "missing_evidence"
    }
    eight = replace(
        old, count=8, observation={"exceptions": {"failed": [6], "unknown": [7]}}
    )
    extend = assess_quality(
        eight, rule, schema, [Change(i) for i in range(8)] + [Change(None)] * 2, now
    )
    assert extend.outstanding(rule) == obs
    assert (
        plan(replace(old, expires=now + timedelta(seconds=1)))
        .finish([])
        .verdict(rule, "use", now + timedelta(seconds=1))
        == "insufficient_evidence"
    )
    assert not plan(method=rule.model_copy(update={"purpose": "other"})).inspect
    assert (
        plan().finish([]).observation.verdict(rule, "other", now) == "rule_inapplicable"
    )
    assert plan(before=replace(old, expires=now)).inspect == {
        0: "expired",
        1: "expired",
    }
    for attr, reason in (("label", False), ("meaning", True)):
        other = DataDescriptor.model_validate(
            a.MODEL | {"fields": {"v": c.TEXT | {attr: "different"}, "unused": c.TEXT}}
        )
        assert bool(plan(model=other).inspect) == reason
    assert plan(
        method=QualityRule.model_validate(
            TEST | {"predicate": {"path": ["v"], "value": "b"}}
        )
    ).inspect == {0: "predicate", 1: "predicate"}


def test_scope_counts_and_authority(client, db):
    model = a.MODEL | {
        "fields": {
            "v": c.TEXT | {"required": False},
            "pick": c.TEXT | {"required": False},
        }
    }
    binding, revision = a.setup(client, db, model)
    rule = TEST | {
        "eligibility": {"path": ["pick"], "value": "in"},
        "acceptLowerBound": True,
        "allowEmpty": True,
    }
    x, base = a.create(client, revision, rules={"quality": rule})
    s = submit(
        client,
        binding,
        [
            {"v": "a", "pick": "in"},
            {"pick": "in"},
            {"v": "b", "pick": "out"},
            {"v": "a"},
        ],
        count=4,
    )["submission"]
    a.permit(client, s, x, read=[["v"], ["pick"]])

    def take(positions, reason):
        assert (
            a.adopt(client, x, base, a.part(s, positions=positions), status=409)[
                "reason"
            ]
            == reason
        )

    take([2], "no_applicable_members")
    take([0, 3], "insufficient_evidence")
    accepted = a.adopt(client, x, base, a.part(s, positions=[0, 1, 2]))
    obs = proof(db, accepted)
    assert [obs[k] for k in ("total", "passed", "unknown", "excluded")] == [2, 1, 1, 1]
    proposed = e.revision(
        client,
        db,
        revision,
        model | {"fields": model["fields"] | {"pick": {"value": {"type": "boolean"}}}},
    )
    authorize(client)
    e.permit(client, proposed, revision)
    affected = e.collect(client, proposed, revision)[x]
    assert {"action": "equality", "path": ["pick"]} in affected[
        "operations"
    ] and "in" not in [i["reason"] for i in affected["differences"]]


def correction_base(api, db, **terms):
    binding, x, base = c.setup(api, db)
    rule = {
        "purpose": "use",
        "eligibility": {"path": ["code"], "value": "a"},
        "predicate": {"path": ["meta", "label"], "value": "old"},
    }
    base = a.change(api, x, base, {"quality": rule})
    first = c.send(
        api,
        binding,
        "append",
        [c.row("a"), c.row("b") | {"meta": {"unit": "u", "label": "bad"}}],
        [c.identity("k"), c.identity("j")],
    )["submission"]
    consent(api, first, x, "append", **terms)
    initial = a.adopt(api, x, base, a.part(first))
    return binding, x, initial


def consent(api, ref, x, action, **terms):
    a.permit(
        api,
        ref,
        x,
        actions=["process", "receipt", "assess"],
        read=c.FIELDS,
        describe=c.FIELDS,
        corrections=[action],
        allowPartial=True,
        **terms,
    )


def test_affected_paths_missing_predecessor_and_no_side_effect(client, db):
    binding, x, initial = correction_base(client, db)
    service = datasets.Datasets(db, g.ctx())

    def review(action, rows, refs):
        ref = c.send(client, binding, action, rows, refs)["submission"]
        consent(client, ref, x, action)
        return service.assess_correction(UUID(x), UUID(ref), quality=True)

    other = review(
        "patch", [[{"path": ["items"], "value": []}]], [c.identity("k", 2, 1)]
    )
    assert not other.quality.plan.inspect and other.verdict == "passed"
    enter = review(
        "patch", [[{"path": ["code"], "value": "a"}]], [c.identity("j", 2, 1)]
    )
    assert enter.quality.plan.inspect == {0: "eligibility"}
    assert (enter.quality.observation.total, enter.quality.observation.failed) == (2, 1)
    assert enter.verdict == "quality_failed"
    changed = review(
        "patch", [[{"path": ["meta"], "value": {"unit": "u"}}]], [c.identity("k", 3, 1)]
    )
    assert (
        changed.quality.plan.inspect == {0: "predicate"}
        and changed.quality.observation.unknown == 1
    )
    extra = review("append", [c.row("a")], [c.identity("new")])
    assert extra.quality.observation.total == 2 and len(extra.quality.plan.inspect) == 1
    removed = review("remove", [{}], [c.identity("k", 4, 1)])
    assert (
        removed.quality.plan.removed == (0,)
        and removed.verdict == "no_applicable_members"
    )
    pending = review("remove", [{}], [c.identity("k", 5)])
    assert (
        pending.verdict == "insufficient_evidence"
        and pending.quality.observation.rates() is None
    )
    ref = c.send(client, binding, "remove", [{}], [c.identity("j", 6, 1)])["submission"]
    c.allow(client, ref, x, "remove")
    assert (
        "quality"
        not in get(client, "submissions/" + ref, dataset=x, scope="batch")["change"]
    )
    get(
        client, "submissions/" + ref, dataset=x, scope="batch", quality=True, status=403
    )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM governance.judgment").fetchone() == (1,)
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
        assert (
            str(storage.current_selections(tx, UUID(x))[""][0]) == initial["selection"]
        )


def test_workbench_quality_preview(db):
    with a.running_server(db.settings, a.service_app) as api:
        binding, x, _ = correction_base(api, db)
        ref = c.send(
            api,
            binding,
            "patch",
            [[{"path": ["code"], "value": "a"}]],
            [c.identity("j", 2, 1)],
        )["submission"]
        consent(api, ref, x, "patch")
        report = get(api, "submissions/" + ref, dataset=x, scope="batch", quality=True)[
            "change"
        ]["quality"]
        assert report["rates"]["lower"] == 0.5 and report["inherited"] == 1
        assert "predicate" not in report and "old" not in str(report)
        run = subprocess.run(
            ["node", str(Path(__file__).parents[1] / "workbench/tests/quality.cjs")],
            input=json.dumps(
                {"base": str(api.base_url).rstrip("/"), "x": x, "ref": ref}
            ),
            check=False,
            capture_output=True,
            timeout=60,
            text=True,
            encoding="utf8",
        )
        assert run.returncode == 0, run.stderr


def test_reuse_does_not_waive_combined_uniqueness_or_purpose(client, db, monkeypatch):
    binding, model = a.setup(client, db, a.MODEL | {"key": [["v"]]})
    s = a.submit_values(client, binding, "ab")
    t = a.submit_values(client, binding, "a")
    x, base = a.create(client, model, rules={"quality": TEST})
    for ref in (s, t):
        a.permit(client, ref, x)
    first = a.adopt(client, x, base, a.part(s))
    base |= {"expectedSelection": first["selection"]}
    g.grant(client, "dataset", x, {"actions": ["adopt"]}, purpose="other")
    g.grant(client, "submission", s, a.PERMIT | {"includeIn": [x]}, purpose="other")
    calls = reads(monkeypatch)
    denied = a.post(
        client,
        f"datasets/{x}/adoptions",
        {
            "purpose": "other",
            "candidate": base | {"content": first["content"], "parts": []},
        },
        token="user",
        status=409,
    )
    assert denied["reason"] == "rule_inapplicable" and not calls
    assert (
        a.adopt(client, x, base, a.part(s), a.part(t, 1), status=409)["reason"]
        == "duplicate_key"
    )
    assert len(calls) == 1 and calls[0]["inspect"] == [2]
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM governance.judgment").fetchone() == (1,)
        assert str(storage.current_selections(tx, UUID(x))[""][0]) == first["selection"]
    unique = a.submit_values(client, binding, "c")
    a.permit(client, unique, x)
    base = a.change(client, x, base, {"quality": TEST | {"minimumPercent": 30}})
    mixed = a.adopt(client, x, base, a.part(s), a.part(unique, 1))
    obs = proof(db, mixed)
    assert (obs["rechecked"], obs["total"], obs["failed"]) == (1, 3, 2)
    assert obs["exceptions"] == {"failed": [1, 2]}
    assert calls[-1]["inspect"] == [2]
