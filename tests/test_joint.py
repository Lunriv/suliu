"""三轮使用公开 HTTP，验收侧另从原库核实事实。保留域只在最后一轮读取。"""

import hashlib
import json
import subprocess
from pathlib import Path
from uuid import UUID

import pytest

from suliu.api import create_app
from suliu.computation.plan import Output, Plan
from suliu.sources import Sources, SourceTarget

from . import test_governance as g
from .test_lineage import MANAGE, authorize, trace
from .test_postgres import running_server
from .test_registry import FLAT, FLAT_ROW, NESTED, A, B
from .test_service import discover_and_read, get, known, query, service_app

db = g.db
ROOT = Path(__file__).parents[1]
A_ROWS = [FLAT_ROW, FLAT_ROW | {"id": "1", "tag": "b", "t": "2026-05-01T00:00:00Z"}]
B_ROWS = [
    {"items": [{"n": False}, {"n": True}]},
    {"n": None, "items": []},
    {"n": "", "items": []},
]
PREDICATE = {"path": ["tag"], "op": "eq", "value": "a"}


def permit(paths, filters=()):
    return {
        "actions": ["list", "verify_delivery"],
        "read": paths + [p["path"] for p in filters],
        "describe": paths + [p["path"] for p in filters],
        "project": paths,
        "disclose": paths,
        "filters": filters,
        "recipient": "user",
    }


def first_round(settings):
    with running_server(settings, service_app) as api:
        source = g.setup_source(api, A, FLAT)
        item = g.submit(api, source, A_ROWS, count=2)
        ref = item["submission"]
        grant = g.grant(
            api, "submission", ref, permit([["id"], ["n"], ["t"]], [PREDICATE])
        )
        authorize(api)
        simple = known(ref, ("id",))
        first = query(api, simple)
        assert first["result"] == [{"c0": "9007199254740993"}, {"c0": "1"}]
        assert query(api, simple, 404, token="viewer")["reason"] == "not_found"
        assert trace(api, ref)["matched"] == 1
        return {
            "source": source,
            "submission": ref,
            "grant": grant["grant"],
            "delivery": first["deliveryRef"],
            "model": first["resolvedInputs"][0]["revision"],
        }


def check_original(api, original):
    receipt = original["delivery"]
    assert get(api, "deliveries/" + receipt)["providedMembers"] == 2
    (back,) = trace(api, receipt, "delivery")["items"]
    assert (
        back["submission"],
        back["grant"],
        back["source"],
        back["binding"],
        back["modelRevision"],
        back["contractRevision"],
        back["providedPositions"],
    ) == (
        original["submission"],
        original["grant"],
        original["source"]["source"],
        1,
        original["model"],
        original["source"]["contractRevision"],
        [0, 1],
    )


def original_round(settings, original):
    from .test_lineage import inventory, stop
    from .test_registry import contract, draft, issue

    source = original["source"]["source"]
    with running_server(settings, service_app) as api:
        check_original(api, original)

        def publish(data):
            rev = g.post(api, "definitions", data | {"shortKey": "next"}, status=201)
            g.grant(
                api,
                "revision",
                rev["revision"],
                {"actions": ["bind", "issue"]},
                token="owner",
                purpose="register",
            )
            issue(api, rev)
            return rev["revision"]

        model = publish(draft(NESTED))
        agreement = publish(contract(model))
        g.grant(
            api,
            "source",
            source,
            {"actions": ["rebind"]},
            token="owner",
            purpose="register",
        )
        new = g.post(
            api,
            f"sources/{source}/bindings",
            {"expectedRevision": 1, "contractRevision": agreement},
            status=201,
        )
        assert new["bindingRevision"] == 2
        g.change(
            api,
            original["grant"],
            {"actions": ["verify_delivery"], "describe": [["id"]]},
        )
        query(api, known(original["submission"], ("id",)), 403)
        order = stop(api, source, {"path": ["id"]}, "source", binding=1)
    with running_server(settings, service_app) as api:
        check_original(api, original)
        g.grant(
            api,
            "submission",
            original["submission"],
            {"actions": ["receipt"]},
            token="owner",
            purpose="send",
        )
        received = g.receipt(api, original, purpose="send")
        assert received["received"] == received["validCount"] == 2
        assert inventory(api, order)["pendingExternal"] == 1
        assert trace(api, original["submission"])["matched"] == 1
        print("original verified", original["delivery"], order["withdrawalRef"])


def test_restart_and_history(db):
    original_round(db.settings, first_round(db.settings))


def joint_app(settings):
    def authority(tx, ctx, old, new):
        if (
            ctx.identity == g.identify("admin")
            and ctx.purpose == "manage"
            and ctx.domain in {"A", "B", "C", "D", "E"}
        ):
            return "verified-domain-authority"

    return create_app(settings, authenticate=g.identify, grant_authority=authority)


def fingerprint():
    parts = [
        ROOT / "pyproject.toml",
        ROOT / "uv.lock",
        ROOT / "workbench/package.json",
        ROOT / "workbench/package-lock.json",
    ]
    for base, mask in [
        ("suliu", "*.py"),
        ("migrations", "*.sql"),
        ("workbench/dist", "*"),
    ]:
        parts.extend(p for p in (ROOT / base).rglob(mask) if p.is_file())
    digest = hashlib.sha256()
    for part in sorted(parts):
        digest.update(part.relative_to(ROOT).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(part.read_bytes()).digest())
    return digest.hexdigest()


def prepare(api, db, domain, model, rows, expected, paths, filters=(), counts=None):
    binding = g.setup_source(api, domain, model)
    item = g.submit(api, binding, rows, domain, count=len(rows), key="first")
    ref = item["submission"]
    grant = g.grant(api, "submission", ref, permit(paths, filters), domain)
    authorize(api, domain)
    g.grant(
        api,
        "submission",
        ref,
        {"describe": paths, "actions": ["receipt"]},
        domain,
        token="owner",
        purpose="send",
    )
    if counts:
        assert item["received"] == item["validCount"] == counts["accepted"]
        for _ in range(counts["replays"]):
            assert (
                g.submit(
                    api, binding, rows, domain, count=len(rows), key="first", status=200
                )
                == item
            )
        second = g.submit(api, binding, rows, domain, count=len(rows), key="second")
        assert second["submission"] != ref
        with db.transaction() as tx:
            assert tx.execute(
                "SELECT count(*) FROM ingestion.submission"
            ).fetchone() == (counts["submissions"],)
    target = SourceTarget(UUID(ref))
    svc = Sources(db, g.ctx(domain=domain))
    keys = list(dict.fromkeys(p[0] for p in paths))
    selected = tuple((k,) for k in keys)
    stored = svc.read(target, selected)
    plan = Plan(outputs=[Output(key=k, path=(k,)) for k in keys])
    computed = svc.evaluate(target, plan)
    assert stored.members == computed.read.members == expected
    context = MANAGE | {"domain": domain.key}
    assert trace(api, ref, ctx=context)["matched"] == 0
    _, reply = discover_and_read(api, domain.key)
    assert reply["result"] == expected
    assert reply["descriptor"] == computed.descriptor.model_dump(
        mode="json", by_alias=True
    )
    assert (
        reply["coverage"] == stored.slice.coverage == "complete"
        and reply["multiplicity"] == "bag"
    )
    assert trace(api, ref, ctx=context)["matched"] == 1
    (back,) = trace(api, reply["deliveryRef"], "delivery", ctx=context)["items"]
    assert {
        tuple(d["path"]) for d in back["dependencies"]
    } == computed.bound.dependencies
    print(
        domain.key,
        binding,
        ref,
        grant["grant"],
        reply["deliveryRef"],
        back["modelRevision"],
    )
    return {
        "domain": domain.key,
        "ref": ref,
        "binding": binding,
        "grant": grant["grant"],
        "reply": reply,
        "expected": expected,
        "counts": counts,
    }


def browser(api, cases):
    result = subprocess.run(
        ["node", str(ROOT / "workbench/tests/joint.cjs")],
        input=json.dumps({"base": str(api.base_url), "cases": cases}),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=150,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture
def bundle():
    if not (ROOT / "workbench/dist/index.html").exists():
        pytest.skip("build workbench before running browser checks")
    before = fingerprint()
    print("frozen", before)
    yield before
    assert fingerprint() == before


def test_known_domains(db, bundle):
    with running_server(db.settings, joint_app, prefix="/unit/platform") as api:
        a = prepare(
            api,
            db,
            A,
            FLAT,
            A_ROWS,
            [{k: v for k, v in r.items() if k != "tag"} for r in A_ROWS],
            [["id"], ["n"], ["t"]],
            [PREDICATE],
        )
        b = prepare(api, db, B, NESTED, B_ROWS, B_ROWS, [["items", "n"], ["n"]])
        g.grant(api, "submission", a["ref"], {"describe": [["id"]]}, token="viewer")
        query(api, known(a["ref"], ("id",)), 403, token="viewer")
        query(api, known(a["ref"], ("id",)) | {"domain": "B"}, 404)
        query(api, known(b["ref"], ("n",)), 404)
        deliveries = browser(api, [a, b])
        for case, delivery in zip([a, b], deliveries, strict=True):
            assert delivery != case["reply"]["deliveryRef"]
            assert (
                get(api, "deliveries/" + delivery, domain=case["domain"])["evidence"]
                == "L0"
            )
        assert trace(api, a["ref"], scope={"path": ["tag"]})["matched"] == 1
        assert trace(api, b["ref"], ctx=MANAGE | {"domain": "B"})["matched"] == 2


@pytest.mark.parametrize(
    ("domain", "filename"),
    [("C", "heldout.json"), ("D", "heldout_d.json"), ("E", "heldout_e.json")],
    ids=["C", "D", "E"],
)
def test_heldout(db, bundle, domain, filename):
    from suliu.model.registry import Domain

    case = json.loads(Path(__file__).with_name(filename).read_text(encoding="utf8"))
    counts = case["counts"]
    with running_server(db.settings, joint_app) as api:
        c = prepare(
            api,
            db,
            Domain("org", domain),
            case["model"],
            case["rows"],
            case["expected"],
            case["paths"],
            [case["filter"]],
            counts,
        )
        (delivery,) = browser(api, [c])
        print("heldout UI", delivery)
    with running_server(db.settings, joint_app) as api:
        context = MANAGE | {"domain": domain}
        page = trace(api, c["ref"], ctx=context)
        history = page["items"]
        while page["nextAfter"]:
            page = trace(api, c["ref"], ctx=context, after=page["nextAfter"])
            history.extend(page["items"])
        assert (
            len(history)
            == page["matched"]
            == page["provided"]
            == counts["deliveries"] + 2
        )
        full = [
            entry["deliveryRef"]
            for entry in history
            if entry["providedMembers"] == counts["accepted"]
        ]
        assert len(full) == counts["deliveries"] and set(full) == {
            delivery,
            c["reply"]["deliveryRef"],
        }
        assert sorted(
            e["providedMembers"] for e in history if e["deliveryRef"] not in full
        ) == [counts["empty"], counts["distinct"]]


def measured_app(settings, *, report):
    """只观测真实用例。时延样本结束后另测一次 Python 分配峰值。"""
    import tracemalloc

    application = joint_app(settings)
    counts = []
    peak = None

    async def observed(scope, receive, send):
        nonlocal peak
        if scope["type"] == "lifespan":
            await application(scope, receive, send)
            report.write_text(
                json.dumps(
                    {
                        "statements": counts,
                        "peak_bytes": peak,
                        "pool": application.state.pool.get_stats(),
                    }
                )
            )
            return
        if scope["type"] != "http" or scope["path"] != "/api/v1/queries":
            return await application(scope, receive, send)
        # 下一笔请求可能先于上一笔的实发确认入库。按进入顺序采样，停服后汇总。
        index = len(counts)
        counts.append(None)
        profile = index == 21
        if profile:
            tracemalloc.start()
        await application(scope, receive, send)
        counts[index] = scope["state"]["db"].statements
        if profile:
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()

    return observed


def test_query_baseline(db, tmp_path):
    from functools import partial
    from statistics import median
    from time import perf_counter

    with running_server(db.settings, joint_app) as api:
        binding = g.setup_source(api, B, NESTED)
        ref = g.submit(api, binding, B_ROWS, B, count=len(B_ROWS))["submission"]
        g.grant(api, "submission", ref, permit([["n"], ["items", "n"]]), B)
    request = known(ref, ("n",), ("items",)) | {"domain": "B"}
    expected = [
        {"c0": r["n"], "c1": r["items"]} if "n" in r else {"c1": r["items"]}
        for r in B_ROWS
    ]
    report = tmp_path / "query.json"
    samples = []
    with running_server(db.settings, partial(measured_app, report=report)) as api:
        for _ in range(22):
            start = perf_counter()
            reply = query(api, request)
            samples.append(1000 * (perf_counter() - start))
            assert reply["result"] == expected and not reply["truncated"]
    stats = json.loads(report.read_text())
    assert len(stats["statements"]) == 22 and min(stats["statements"]) > 0
    assert stats["peak_bytes"] > 0
    warm = samples[1:-1]
    print("query pool", stats["pool"])
    print(
        f"first_ms={samples[0]:.2f} p50_ms={median(warm):.2f} p95_ms={sorted(warm)[18]:.2f} "
        f"rps={20000 / sum(warm):.2f} statements={set(stats['statements'])} peak_bytes={stats['peak_bytes']}"
    )
