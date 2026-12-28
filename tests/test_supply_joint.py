"""06.5 在已构建服务上从公开入口走完两版供应。期望值随输入给定。"""

import json
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from suliu.api import create_app
from suliu.model.registry import Domain

from . import test_adoption as a
from . import test_corrections as c
from . import test_governance as g
from . import test_judgments as judgments
from . import test_lineage as lineage
from . import test_mapping as mapping
from . import test_quality as q
from . import test_quality_trace as quality
from . import test_releases as release
from . import test_supply as supply
from . import test_supply_stop as exit_check
from .test_joint import fingerprint
from .test_postgres import running_server
from .test_registry import A, contract, draft, post
from .test_service import get, known, query, service_app
from .test_sources import register

base_db = a.base_db
db = a.db


def acceptance_app(settings, domain):
    def authority(tx, ctx, old, new):
        if (
            ctx.identity == g.identify("admin")
            and ctx.purpose == "manage"
            and ctx.domain in (A.key, domain.key)
        ):
            return "acceptance-authority"

    return create_app(settings, authenticate=g.identify, grant_authority=authority)


def register_pair(api, domain, case):
    for key in (A, domain):
        mapping.allow(api, "domain", None, key, "register", "register_source")
    schema = case["descriptor"]
    agreement = mapping.register(api, draft(schema), domain)
    model = agreement["revision"]
    spec = contract(model)
    spec["draft"]["body"]["changes"] = c.POLICY | {"writable": [case["path"]]}
    initial = mapping.register(api, spec, domain)
    first, second = [
        register(api, initial, domain, key=key, trusted=False)
        for key in ("left", "right")
    ]
    mapping.allow(api, "source", first["source"], domain, "submit", purpose="send")

    # 同一字段身份只更新显示名。第二个来源独立换绑，第一端保持原契约。
    revised = deepcopy(schema)
    revised["fields"][case["path"][0]]["label"] = "Updated"
    for entity in (agreement, initial):
        mapping.allow(api, "definition", entity["definition"], domain, "revise")
    version = mapping.register(api, draft(revised, model), domain, previous=agreement)
    amendment = contract(version["revision"], initial["revision"])
    amendment["draft"]["body"]["changes"] = spec["draft"]["body"]["changes"]
    updated = mapping.register(api, amendment, domain, previous=initial)
    return model, first, c.rebind(api, second, updated, domain)


def check_mapping(api, domain, case, model):
    other = mapping.register(api, draft(case["descriptor"]))["revision"]
    pair = other, model
    assert other != model
    options = {"path": case["path"], "readerDomain": domain.key}
    assert mapping.compare(api, pair, [], **options)["reasons"] == ["mapping_required"]
    spec = mapping.mapping(pair, peer=domain)
    spec["draft"]["body"]["fields"] = [
        {"source": case["path"], "target": case["path"], "relation": "equivalent"}
    ]
    link = mapping.register(api, spec)["revision"]
    assert mapping.compare(api, pair, [link], **options)["status"] == "resolved"
    assert mapping.compare(
        api, pair, [link], reverse=True, writerDomain=domain.key, path=case["path"]
    )["reasons"] == ["direction"]
    return link


def test_publication_denominator_after_narrowing(db):
    """收紧到六个通过项后，不能再按可见子集给十项内容放行。"""
    with running_server(db.settings, service_app) as api:
        rule = q.TEST | {"stage": "publication", "expected": 10, "minimumPercent": 80}
        binding, x, base = release.setup(
            api, db, {"quality": rule}, release.ACTIONS + ["assess_quality"]
        )
        version = release.adopt(api, binding, x, base, "aaaaaabbbb")
        fixed = version | {"requirement": base["requirement"]}
        decision = judgments.assess(api, fixed, stage="publication")
        obs = decision["observation"]
        assert (obs["total"], obs["passed"], obs["failed"]) == (10, 6, 4)
        assert decision["verdict"] == "quality_failed"
        content = version["content"]
        doc = release.prepare(api, x, content)
        assert doc["missing"] == {content: ["quality_failed"]}

        g.change(
            api,
            version["grant"],
            a.PERMIT | {"includeIn": [x], "positions": list(range(6))},
        )
        for denied in (
            judgments.assess(api, fixed, stage="publication", status=404),
            release.prepare(api, x, content, status=404),
        ):
            assert denied["reason"] == "not_found" and "observation" not in denied


def test_new_domain_cycle(db):
    case = json.loads(
        Path(__file__).with_name("heldout_p2.json").read_text(encoding="utf8")
    )
    verify_release_cycle(db, case)


def verify_release_cycle(db, case):
    stamp = fingerprint()
    expected = case["expected"]
    domain = Domain("org", case["domain"])
    factory = partial(acceptance_app, domain=domain)
    use = {"domain": domain.key, "purpose": "use"}
    govern = use | {"purpose": "govern"}
    path = case["path"]
    fields = [path, case["private"], case["qualifier"]["path"]]
    with running_server(db.settings, factory) as api:
        model, left, right = register_pair(api, domain, case)
        link = check_mapping(api, domain, case, model)
        grant = partial(g.grant, api, domain=domain)
        grant("domain", None, {"actions": ["register_dataset", "issue_quality"]})
        grant("revision", model, {"actions": ["bind"]})
        rule = {
            "purpose": "use",
            "expected": 4,
            "minimumPercent": 50,
            "predicate": case["qualifier"],
        }
        target = post(
            api,
            "datasets",
            use
            | {
                "namespace": "n",
                "stableKey": "X",
                "modelRevision": model,
                "requirements": {"quality": [rule, rule | {"stage": "publication"}]},
            },
            domain,
            token="user",
            status=201,
        )
        x = target["dataset"]
        grant("dataset", x, {"actions": ["adopt"]})
        supply.permit(api, x, domain=domain)
        grant(
            "dataset",
            x,
            {
                "actions": ["query_supply", "verify_delivery"],
                "recipient": "owner",
                "processor": {
                    "actor": "bot",
                    "subject": "user",
                    "delegation": "agent",
                    "role": "member",
                },
                "supply": [
                    {
                        "scopeKey": "main",
                        "port": "dataset",
                        "revision": model,
                        "fields": [path],
                    }
                ],
            },
            token="owner",
        )
        lineage.authorize(api, domain)
        grant(
            "dataset",
            x,
            {"actions": ["verify_quality"]},
            token="viewer",
            purpose="govern",
        )
        grant(
            "domain",
            None,
            {
                "actions": [
                    "trace",
                    "withdraw",
                    "dispose_representation",
                    "verify_disposition",
                ]
            },
            token="owner",
            purpose="govern",
        )

        def receive(binding, values, refs, action="append"):
            sub = c.send(api, binding, action, values, refs, domain=domain)[
                "submission"
            ]
            paths = fields if action == "append" else [path]
            common = {
                "actions": ["process", "assess"],
                "corrections": [action],
                "includeIn": [x],
                "combineIn": [x],
                "read": paths,
            }
            read = (
                {
                    "describe": [path],
                    "disclose": [path],
                    "project": [path],
                    "recipient": "user",
                }
                if binding == left
                else {}
            )
            grant(
                "submission", sub, common | read | {"copyUntil": "2090-01-01T00:00:00Z"}
            )
            grant("submission", sub, common, token="viewer")
            # 只有第二个来源的基础批次按内部条件筛选，消费者无权查看条件。
            filters = (
                [case["qualifier"]] if binding == right and action == "append" else []
            )
            grant(
                "submission",
                sub,
                common
                | {"internal": filters, "disclose": [path], "recipient": "owner"},
                token="agent",
            )
            return sub

        s, t = [
            receive(b, rows, [c.identity(str(i)) for i in range(len(rows))])
            for b, rows in zip((left, right), case["batches"], strict=True)
        ]
        direct = known(s, tuple(path)) | use
        assert sorted(r["c0"] for r in query(api, direct)["result"]) == sorted(
            expected["direct"]
        )
        query(api, direct, expected["deniedSource"], "owner")
        query(api, direct | {"domain": A.key}, 404)
        base = {
            "requirement": target["requirement"],
            "basis": "assessed",
            "modelRevision": model,
            "expectedSelection": None,
        }

        def adopt(**terms):
            return post(
                api,
                f"datasets/{x}/adoptions",
                use | {"candidate": base | terms},
                domain,
                token="user",
                status=201,
            )

        def publish(content, previous=None):
            doc = release.prepare(
                api, x, content, previous, supply=supply.WINDOW, domain=domain
            )
            assert doc["missing"] == {}
            result = release.choose(
                api, doc["manifest"]["release"], previous, domain=domain
            )
            judgment = result["evidence"][0]["judgment"]
            item = quality.trace(api, judgment, ctx=govern)["items"][0]
            assert item["stage"] == "publication" and item["verdict"] == "passed"
            obs = item["quality"]["observation"]
            assert {k: obs[k] for k in expected["quality"]} == expected["quality"]
            return result

        v1 = adopt(parts=[a.part(s, 0, [0, 1]), a.part(t, 1)])
        first = publish(v1["content"])
        get(
            api,
            "capabilities",
            kind="dataset",
            target=x,
            supply=True,
            token="owner",
            status=404,
        )

        def issue():
            body = supply.request(api, x, repeat=True, domain=domain, field_path=path)
            assert all(o["path"] == path for o in body["projection"])
            return body

        def delivered(body, version):
            reply = query(api, body, token="owner")
            assert (
                reply["consistency"] == "fixed_selection" and len(reply["outputs"]) == 2
            )
            assert all(
                hidden not in str(reply)
                for hidden in (s, t, case["qualifier"]["path"][0])
            )
            for col, out in zip(body["projection"], reply["outputs"], strict=True):
                assert (col["role"], col["ordinal"]) == (out["role"], out["ordinal"])
                key = col["key"]
                assert sorted(row[key] for row in out["result"]) == sorted(
                    expected[version]
                )
                value = out["descriptor"]["fields"][key]["value"]
                declared = case["descriptor"]
                for name in path:
                    declared = declared["fields"][name]["value"]
                for attr in ("type", "unit", "scale", "precision", "dimension"):
                    assert value[attr] == declared[attr]
            return reply["deliveryRef"]

        request = issue()
        patch = receive(
            right,
            [[{"path": path, "value": case["replaceValue"]}]],
            [c.identity("0", 2, 1)],
            "patch",
        )
        v2 = adopt(expectedSelection=v1["selection"], correction=patch, parts=[])
        old = delivered(request, "v1")
        new = publish(v2["content"], first["selection"])
        query(api, request, expected["staleSelection"], "owner")
        current = issue()
        latest = delivered(current, "v2")
        ui = supply.workbench(
            api,
            domain,
            x,
            v2["content"],
            expected["v2"],
            new["selection"],
            field_path=path,
        )

    with running_server(db.settings, factory) as api:
        for ref, version, origins in [
            (old, "v1", {s, t}),
            (latest, "v2", {s, t, patch}),
            (ui, "v2", {s, t, patch}),
        ]:
            receipt = get(api, "deliveries/" + ref, token="owner", domain=domain.key)
            assert receipt["evidence"] == "L0"
            detail = lineage.trace(api, ref, "delivery", ctx=govern)["items"][0]
            assert len(detail["supplyInputs"]) == 2
            for port in detail["supplyInputs"]:
                contributions = [
                    p
                    for p in detail["contributions"]
                    if (p["inputRole"], p["inputOrdinal"])
                    == (port["role"], port["ordinal"])
                ]
                actual = {p["submission"] for p in contributions}
                assert (
                    actual == origins
                    and len(actual) == expected[version + "ContributorsPerRole"]
                )
                assert all(
                    p["binding"] == (1 if p["submission"] == s else 2)
                    for p in contributions
                )
        exit_check.stop(
            api, new["manifest"]["release"], new["selection"], domain=domain
        )
        query(api, current, expected["afterStop"], "owner")
        assert sorted(r["c0"] for r in query(api, direct)["result"]) == sorted(
            expected["direct"]
        )
        order = lineage.stop(api, patch, ctx=govern)

        def inventory(**opts):
            return lineage.inventory(api, order, domain=domain.key, **opts)

        page = inventory()
        assert page["pendingExternal"] == 2 and {
            i["deliveryRef"] for i in page["items"]
        } == {latest, ui}
        withdrawal = order["withdrawalRef"]

        def verify(proof):
            return lineage.post(
                api,
                f"withdrawals/{withdrawal}/verifications",
                {"proof": proof},
                ctx=govern,
                token="owner",
                status=201,
            )

        for ref in (latest, ui):
            assert verify(
                {
                    "kind": "external",
                    "delivery": ref,
                    "holder": "owner",
                    "outcome": "erased",
                    "evidence": "reviewed-" + ref,
                    "observedAt": datetime.now(UTC).isoformat(),
                }
            )["verified"]
        assert inventory()["pendingExternal"] == 0
        # 局部字段合并后的共享行仍受保留约束。只对独立原件执行已获准的隔离和删除。
        affected = inventory(view="copies")["items"]
        raw = next(i for i in affected if i["submission"] == patch)
        assert any(
            "restricted_scope" in i["holds"] for i in affected if not i["submission"]
        )
        for action in ("isolate", "erase"):
            receipt = lineage.post(
                api,
                f"representations/{raw['representation']}/disposals",
                {
                    "instruction": {
                        "action": action,
                        "basis": "approved",
                        "withdrawalRef": withdrawal,
                    }
                },
                ctx=govern,
                token="owner",
                status=201,
            )
        assert verify(
            {"kind": "local", "holder": domain.key, "receipt": receipt["receipt"]}
        )["verified"]
        assert inventory()["provided"] == 2
        print(
            "domain cycle",
            domain.key,
            stamp,
            link,
            s,
            t,
            patch,
            v1["content"],
            v2["content"],
            first["selection"],
            new["selection"],
            old,
            latest,
            ui,
            withdrawal,
            receipt["receipt"],
        )
    assert fingerprint() == stamp
