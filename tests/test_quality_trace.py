"""04.4 历史关系、总体与当前操作分别核权。"""

import json
import subprocess
from pathlib import Path

from . import test_adoption as a
from . import test_corrections as c
from . import test_governance as g
from . import test_judgments as j
from . import test_lineage as l
from . import test_quality as q

base_db = a.base_db
db = a.db
client = g.client


def trace(
    client,
    ref,
    kind="judgment",
    *,
    purpose=None,
    status=200,
    ctx=l.MANAGE,
    token="viewer",
    **extra,
):
    start = {"target": {"kind": kind, "ref": ref}, "scope": {"purpose": purpose}}
    return l.post(
        client,
        "lineage-queries",
        {"granularity": "quality", "direction": "backward", "start": start} | extra,
        status=status,
        ctx=ctx,
        token=token,
    )


def verify(client, x, token="viewer", purpose="govern"):
    return g.grant(
        client,
        "dataset",
        x,
        {"actions": ["verify_quality"]},
        token=token,
        purpose=purpose,
    )


def setup(client, db):
    binding, revision = a.setup(
        client, db, a.MODEL | {"fields": {"v": c.TEXT | {"required": False}}}
    )
    s = q.submit(client, binding, [{"v": "private"}, {}], count=2)["submission"]
    rule = q.TEST | {
        "predicate": {"path": ["v"], "value": "private"},
        "acceptLowerBound": True,
    }
    strict = rule | {"purpose": "strict", "acceptLowerBound": False}
    x, base = a.create(client, revision, rules={"quality": [rule, strict]})
    a.permit(client, s, x)
    first = a.adopt(client, x, base, a.part(s))
    j.reviewer(client, x, s)
    j.reviewer(client, x, s, purpose="strict")
    insufficient = j.assess(client, first, purpose="strict")
    passed = j.assess(client, first)
    l.authorize(client)
    return x, s, base, first, insufficient, passed


def test_quality_visibility_scope_and_paging(client, db, monkeypatch):
    x, s, _, first, strict, passed = setup(client, db)
    assert first["quality"]["observation"]["unknown"] == 1
    calls = q.reads(monkeypatch)
    trace(client, first["judgment"], ctx={"domain": "A", "purpose": "use"}, status=403)
    l.authorize(client, g.B)
    trace(client, first["judgment"], ctx=l.MANAGE | {"domain": "B"}, status=404)
    page = trace(client, first["content"], "content", limit=1)
    assert page["visibility"] == "references" and page["truncated"]
    assert (
        not {"verdict", "quality", "expected", "minimumPercent"}
        & page["items"][0].keys()
    )
    assert "private" not in str(page) and "unknown" not in str(page)
    verify(client, x)
    trace(client, first["content"], "content", after=page["nextAfter"], status=409)
    page = trace(client, first["content"], "content", limit=1)
    assert page["visibility"] == "summary" and page["submissions"] == [s]
    latest = page["items"][0]
    assert latest["judgment"] == passed["judgment"] and latest["selection"] is None
    assert (
        latest["evidence"] == first["judgment"]
        and latest["prior"] == strict["judgment"]
    )
    assert latest["quality"]["inherited"] == 2 and not latest["quality"]["rechecked"]
    trace(
        client,
        first["content"],
        "content",
        purpose="strict",
        after=page["nextAfter"],
        status=409,
    )
    older = trace(client, first["content"], "content", after=page["nextAfter"])
    assert [v["judgment"] for v in older["items"]] == [
        strict["judgment"],
        first["judgment"],
    ]
    assert not older["truncated"]
    assert older["items"][0]["verdict"] == "insufficient_evidence"
    assert older["items"][1]["selection"] == first["selection"]
    assert trace(client, first["selection"], "selection")["items"] == older["items"][1:]
    assert (
        trace(client, first["content"], "content", purpose="strict")["items"]
        == older["items"][:1]
    )
    for result in (page, older):
        assert not any(
            k in str(result)
            for k in ("private", "exceptions", "predicate", "eligibility", "positions")
        )
    assert not calls
    # 响应预算也可触发分页。不能把展示截断解释为没有早期判断。
    with g.TestClient(
        a.service_app(db.settings.model_copy(update={"max_response_bytes": 2400}))
    ) as small:
        expected = page["items"] + older["items"]
        seen = []
        after = None
        while len(seen) < len(expected):
            response = small.post(
                "/api/v1/lineage-queries",
                headers={"Authorization": "Bearer viewer"},
                json=l.MANAGE
                | {
                    "start": {"target": {"kind": "content", "ref": first["content"]}},
                    "direction": "backward",
                    "granularity": "quality",
                    "after": after,
                },
            )
            assert response.status_code == 200 and len(response.content) <= 2400
            batch = response.json()
            assert batch["items"] and len(batch["items"]) < len(expected)
            seen.extend(batch["items"])
            after = batch["nextAfter"]
            assert bool(after) == batch["truncated"] == (len(seen) < len(expected))
        assert seen == expected
    assert not calls


def test_approval_is_the_one_used_by_selection(client, db):
    x, s, base, first, _, _ = setup(client, db)
    verify(client, x)
    current = a.change(
        client,
        x,
        base | {"expectedSelection": first["selection"], "content": first["content"]},
        {
            "quality": q.TEST
            | {
                "predicate": {"path": ["v"], "value": "private"},
                "requireApproval": True,
                "acceptLowerBound": True,
            }
        },
    )
    approved = j.assess(client, current)
    release = j.assess(client, current, prior=approved["judgment"])
    actual = a.adopt(client, x, current | {"approval": release["judgment"]})
    later = j.assess(client, current, prior=approved["judgment"])
    assert release["judgment"] != later["judgment"]
    old = trace(client, first["selection"], "selection")["items"][0]
    assert not old["approval"] and old["requirement"] == base["requirement"]
    used = trace(client, actual["selection"], "selection")["items"][0]
    assert (
        used["approval"] == release["judgment"]
        and used["judgment"] == actual["judgment"]
    )
    assert used["decision"] == actual["decision"] and used["actor"] == "user"
    proof = trace(client, used["approval"])["items"][0]
    assert proof["assessment"] == approved["judgment"] and proof["actor"] == "viewer"
    assert "quality" not in proof and proof["decision"] == release["decision"]
    assert (
        trace(client, proof["assessment"])["items"][0]["evidence"] == first["judgment"]
    )
    l.stop(client, s)
    assert trace(client, actual["selection"], "selection")["items"][0] == used
    j.assess(client, current, status=404)


def test_workbench_verification(db):
    with a.running_server(db.settings, a.service_app) as api:
        x, _, base, first, _, _ = setup(api, db)
        verify(api, x)
        g.grant(
            api,
            "content",
            first["content"],
            {"actions": ["list"]},
            token="viewer",
            purpose="govern",
        )
        g.grant(
            api, "domain", None, {"actions": ["trace"]}, token="owner", purpose="govern"
        )
        current = a.change(
            api,
            x,
            base,
            {
                "quality": q.TEST
                | {
                    "predicate": {"path": ["v"], "value": "private"},
                    "requireApproval": True,
                    "acceptLowerBound": True,
                }
            },
        )
        run = subprocess.run(
            [
                "node",
                str(Path(__file__).parents[1] / "workbench/tests/quality-trace.cjs"),
            ],
            input=json.dumps(
                {
                    "base": str(api.base_url).rstrip("/"),
                    "x": x,
                    "first": first,
                    "current": current,
                }
            ),
            check=False,
            capture_output=True,
            timeout=70,
            text=True,
            encoding="utf8",
        )
        assert run.returncode == 0, run.stderr


def test_empty_unknown_and_unrequired_are_distinct(client, db):
    binding, model = a.setup(
        client, db, a.MODEL | {"fields": {"v": c.TEXT | {"required": False}}}
    )
    source = q.submit(client, binding, [{"v": "a"}, {}], count=2)["submission"]
    x, base = a.create(client, model)
    a.permit(client, source, x)
    j.reviewer(client, x, source)
    l.authorize(client)
    verify(client, x)
    first = a.adopt(client, x, base, a.part(source))
    assert trace(client, first["selection"], "selection")["items"] == []
    rule = {
        "purpose": "use",
        "eligibility": {"path": ["v"], "value": "a"},
        "allowEmpty": True,
    }
    current = a.change(client, x, base, {"quality": rule})
    unknown = j.assess(client, first | current)
    detail = trace(client, unknown["judgment"])["items"][0]
    assert detail["verdict"] == "insufficient_evidence"
    assert detail["quality"]["observation"]["total"] is None
    assert detail["quality"]["observation"]["undetermined"] == 1
    assert detail["quality"]["rates"] is None
    empty = a.adopt(
        client,
        x,
        current | {"expectedSelection": first["selection"]},
        a.part(source, positions=[]),
    )
    zero = trace(client, empty["selection"], "selection")["items"][0]
    assert zero["quality"]["observation"]["total"] == 0
    assert zero["quality"]["rates"] is None and zero["verdict"] == "passed"
    assert trace(client, first["selection"], "selection")["items"] == []
