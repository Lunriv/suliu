"""06.5 同一投影在直读、受管与正式供应下的本机 HTTP 对照。"""

import json
from functools import partial
from statistics import median
from time import perf_counter

from . import test_adoption as a
from . import test_governance as g
from . import test_joint as joint
from . import test_supply as supply
from .test_postgres import running_server
from .test_service import USE, known, query, service_app
from .test_sources import register

base_db = a.base_db
db = a.db


def cases(api, db):
    left, model = a.setup(api, db)
    sources = [left]
    for key in ("middle", "right"):
        item = register(api, {"revision": left["contractRevision"]}, key=key)
        g.grant(
            api,
            "source",
            item["source"],
            {"actions": ["submit"]},
            token="owner",
            purpose="send",
        )
        sources.append(item)

    read = {k: [["v"]] for k in ("read", "describe", "project", "disclose")}
    read["recipient"] = "owner"
    for size, count in ((3, 1), (3, 3), (9, 3)):
        label = f"{size}-{count}"
        x, base = a.create(api, model, label)
        parts = []
        width = size // count
        values = "abcdefghi"[:size]
        for n, binding in enumerate(sources[:count]):
            ref = a.submit_values(api, binding, values[width * n : width * (n + 1)])
            parts.append(a.part(ref, n))
            a.permit(api, ref, x)
            process = a.PERMIT | {"includeIn": [x], "combineIn": [x]}
            g.grant(api, "submission", ref, process, token="viewer")
            g.grant(api, "submission", ref, process | read, token="owner")
        adopted = a.adopt(api, x, base, *parts)
        supply.permit(api, x)
        g.grant(
            api,
            "dataset",
            x,
            read
            | {
                "actions": ["query_supply"],
                "supply": [
                    {
                        "scopeKey": "main",
                        "port": "dataset",
                        "revision": model,
                        "fields": [["v"]],
                    }
                ],
            },
            token="owner",
        )
        supply.publish(api, x, adopted["content"])
        if count == 1:
            yield label, "direct", known(parts[0]["submission"], ("v",)), values
        yield (
            label,
            "managed",
            USE
            | {
                "inputs": [
                    {
                        "target": {"kind": "dataset", "ref": x},
                        "role": "dataset",
                        "ordinal": 0,
                    }
                ],
                "projection": [{"path": ["v"], "key": "c0"}],
            },
            values,
        )
        yield label, "supply", supply.request(api, x), values
        if size == 9:
            request = supply.request(api, x, repeat=True)
            with db.transaction() as tx:
                before = tx.execute("SELECT count(*) FROM service.handoff").fetchone()
            assert query(api, request, 422, "owner")["reason"] == "input_limit"
            with db.transaction() as tx:
                assert (
                    tx.execute("SELECT count(*) FROM service.handoff").fetchone()
                    == before
                )


def test_query_resources(db, tmp_path):
    with g.TestClient(service_app(db.settings)) as api:
        inputs = list(cases(api, db))
    counts = {}
    for label, kind, body, values in inputs:
        report = tmp_path / f"{kind}-{label}.json"
        elapsed = []
        key = body["projection"][0]["key"]
        # 与 P1 同一采样顺序。独立进程冷启后发 1 + 20 次，末次仅作内存采样。
        with running_server(
            db.settings, partial(joint.measured_app, report=report)
        ) as api:
            for _ in range(22):
                start = perf_counter()
                reply = query(api, body, token="owner")
                elapsed.append(1000 * (perf_counter() - start))
                rows = (
                    reply["outputs"][0]["result"]
                    if kind == "supply"
                    else reply["result"]
                )
                assert sorted(r[key] for r in rows) == list(values)
        stats = json.loads(report.read_text())
        statements = stats["statements"]
        assert len(statements) == 22 and min(statements) > 0 and stats["peak_bytes"] > 0
        counts[label, kind] = set(statements)
        warm = elapsed[1:-1]
        print(
            "resource",
            kind,
            label,
            json.dumps(
                {
                    "cold_ms": round(elapsed[0], 2),
                    "p50_ms": round(median(warm), 2),
                    "p95_ms": round(sorted(warm)[18], 2),
                    "rps": round(20000 / sum(warm), 2),
                    "sql": sorted(set(statements)),
                    "peak_bytes": stats["peak_bytes"],
                    "pool": stats["pool"],
                }
            ),
            flush=True,
        )
    for kind in ("managed", "supply"):
        # 同样的三个来源从三行增加到九行，不得按成员重复核权。
        assert counts["3-3", kind] == counts["9-3", kind]
