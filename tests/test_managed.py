"""01C 按公开描述读取受管数据，同一交接核对组成、实发和撤回。"""

import json
import subprocess
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from suliu import ingestion
from suliu.computation.plan import Output, Plan
from suliu.managed import Current
from suliu.sources import Sources

from . import test_adoption as a
from . import test_governance as g
from .test_lineage import authorize, inventory, stop, trace
from .test_postgres import running_server
from .test_service import USE, get, known, query, service_app
from .test_sources import register, submit

base_db = a.base_db
db = a.db
client = g.client

QUALIFIER = {"path": ["gate"], "value": "open"}
VALUE = [["v"]]
PROCESSOR = {"subject": "owner", "actor": "owner", "role": "member"}
TARGET = {
    "actions": ["list", "verify_delivery"],
    "read": VALUE,
    "project": VALUE,
    "describe": VALUE,
    "disclose": VALUE,
    "recipient": "viewer",
    "processor": PROCESSOR,
}


def setup(api, db, *, copy_until=None):
    schema = a.MODEL | {
        "fields": {k: {"value": {"type": "text"}} for k in ("v", "gate")}
    }
    first, model = a.setup(api, db, schema)
    second = register(api, {"revision": first["contractRevision"]}, key="second")
    g.grant(
        api,
        "source",
        second["source"],
        {"actions": ["submit"]},
        token="owner",
        purpose="send",
    )

    def receive(binding, values):
        return submit(
            api, binding, [{"v": v, "gate": "open"} for v in values], count=len(values)
        )["submission"]

    s, t = receive(first, "abc"), receive(second, "bd")
    x, base = a.create(api, model)
    y, other = a.create(api, model, "Y")
    for ref, targets in ((s, [x, y]), (t, [x])):
        a.permit(
            api,
            ref,
            *targets,
            actions=["process", "receipt"],
            read=[["v"], ["gate"]],
            copyUntil=copy_until,
        )
        p = {
            "actions": ["process"],
            "includeIn": targets,
            "combineIn": targets,
            "read": VALUE,
            "disclose": VALUE,
            "recipient": "viewer",
        }
        if ref == t:
            p.update(read=[["v"], ["gate"]], internal=[QUALIFIER])
        grant = g.grant(api, "submission", ref, p, token="owner")["grant"]
    adopted = a.adopt(api, x, base, a.part(s, 0, [0, 1]), a.part(t, 1))
    a.adopt(api, y, other, a.part(s, 0, [1]))
    for ref in (x, y):
        g.grant(api, "dataset", ref, TARGET, token="viewer")
    g.grant(api, "content", adopted["content"], TARGET, token="viewer")
    authorize(api)
    return x, y, s, t, adopted, grant, second


def request(api, ref, kind="dataset"):
    entries = get(api, "catalog", kind=kind, token="viewer")["items"]
    entry = next(e for e in entries if e["target"]["ref"] == ref)
    options = dict(entry["description"])
    assert options.pop("operationId") == "getCapabilities"
    spec = get(api, "capabilities", token="viewer", **options)
    assert "gate" not in str(spec) and "processor" not in str(spec)
    op = next(o for o in spec["operations"] if o["operation"] == "query")
    return USE | {
        "inputs": op["inputs"],
        "projection": [{"path": op["fields"]["project"][0], "key": "out"}],
    }


def test_source_and_managed_two_step_chain_matches_simple_plan(client, db, monkeypatch):
    from .test_calculations import post, request_for
    from .test_quality import reads

    fields = {k: {"value": {"type": "text"}} for k in ("v", "unused")}
    columns = [[k] for k in fields]
    schema = a.MODEL | {"fields": fields}
    binding, model = a.setup(client, db, schema)
    dataset, target = a.create(client, model)
    rows = [{"v": value, "unused": str(i)} for i, value in enumerate("aba")]
    ref = submit(client, binding, rows, count=3)["submission"]
    a.permit(client, ref, dataset, read=columns)
    selected = a.adopt(client, dataset, target, a.part(ref))
    # 两列都获准，按投影需求只读 v。相同的 v 对应不同的 unused。
    access = {key: columns for key in ("read", "project", "describe", "disclose")}
    access["recipient"] = "owner"
    g.grant(client, "domain", None, {"actions": ["evaluate"]}, token="owner")
    g.grant(
        client,
        "submission",
        ref,
        access | {"actions": ["process"], "includeIn": [dataset]},
        token="owner",
    )
    g.grant(client, "dataset", dataset, access, token="owner")
    chain = request_for(ref, "v")
    first = chain["definition"]["outputs"][0]
    chain["definition"]["nodes"].append(
        {
            "key": "reduce",
            "source": first["source"],
            "ports": [
                {
                    "key": "unique",
                    "outputs": [{"key": "c0", "expr": ["display"]}],
                    "distinct": True,
                }
            ],
        }
    )
    first["source"] = {"node": "reduce", "port": "unique"}
    scans = reads(monkeypatch)
    for role, address in (
        ("source", {"kind": "source_slice", "ref": ref}),
        ("dataset", {"kind": "dataset", "ref": dataset}),
    ):
        simple = USE | {
            "inputs": [{"role": role, "ordinal": 0, "target": address}],
            "projection": [{"key": "c0", "path": ["v"]}],
            "distinct": True,
        }
        chain["inputs"][0]["target"] = address
        start = len(scans)
        baseline = query(client, simple, token="owner")
        assert len(scans) == start + 1
        evaluated = post(client, "evaluations", {"evaluation": chain}, token="owner")
        assert len(scans) == start + 2
        assert sorted(r["c0"] for r in baseline["result"]) == ["a", "b"]
        assert sorted(r["c0"] for r in evaluated["outputs"][0]["rows"]) == ["a", "b"]
    # 旧计划在 SQL 中投影，新链读取叶字段后在本次求值中消费临时输出。
    for params in scans:
        assert params["rep0"] == scans[0]["rep0"]
        assert params["rows0"] == [0, 1, 2] and "rows1" not in params
        assert [
            path
            for key, path in params.items()
            if key.startswith("branch") or (key.startswith("f") and key[1:].isdigit())
        ] == [["v"]]
    with db.transaction() as tx:
        assert tx.execute("SELECT id::text FROM storage.revision").fetchall() == [
            (selected["content"],)
        ]
        assert tx.execute(
            """SELECT (SELECT count(*) FROM runtime.task), (SELECT count(*) FROM runtime.run),
                      (SELECT count(*) FROM computation.production),
                      (SELECT count(*) FROM computation.result),
                      (SELECT count(*) FROM service.delivery)"""
        ).fetchone() == (0, 0, 0, 0, 4)


def test_managed_delivery(client, db):
    x, y, s, t, adopted, grant, _second = setup(client, db)
    content = adopted["content"]
    current = request(client, x)
    fixed = request(client, content, "content")
    get(client, f"datasets/{x}/revisions/{content}", token="viewer")
    get(client, f"datasets/{y}/revisions/{content}", token="viewer", status=404)
    assert get(client, "catalog", token="viewer")["items"] == []
    query(client, known(s, ("v",)), 404, "viewer")
    result = Sources(db, g.ctx("viewer")).evaluate(
        Current(kind="dataset", ref=UUID(x)),
        Plan(outputs=(Output(key="out", path=("v",)),)),
    )
    assert len(result.read.members) == 4
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)
    for body, expected in (
        (current, "abbd"),
        (fixed, "abbd"),
        (current | {"distinct": True}, "abd"),
    ):
        reply = query(client, body, token="viewer")
        assert sorted(r["out"] for r in reply["result"]) == list(expected)
        assert reply["contents"][0]["content"] == content
        assert "gate" not in str(reply) and t not in str(reply)
        proof = get(client, "deliveries/" + reply["deliveryRef"], token="viewer")
        assert proof["evidence"] == "L0" and proof["contents"] == reply["contents"]
        assert proof["target"]["kind"] == body["inputs"][0]["target"]["kind"]
    limited = query(client, current | {"limit": 2}, token="viewer")
    assert limited["truncated"] and len(limited["result"]) == 2
    history = trace(client, x, "dataset", limit=1)
    assert [
        history[k] for k in ("provided", "recipients", "inputs", "contributions")
    ] == [4, 1, 4, 8]
    page = trace(client, x, "dataset", limit=1, after=history["nextAfter"])
    assert page["items"][0]["deliveryRef"] != history["items"][0]["deliveryRef"]
    detail = trace(client, reply["deliveryRef"], "delivery")["items"][0]
    assert [part["submission"] for part in detail["contributions"]] == [s, t]
    assert detail["contributions"][1]["grant"] == grant
    assert "open" not in str(detail)
    assert list(detail["duplicateGroups"].values()) == [[1, 2]]
    condition = {"path": ["gate"], "position": 0}
    assert not trace(client, s, scope=condition)["matched"]
    assert trace(client, t, scope=condition)["matched"] == 4
    assert trace(client, content, "content", {"position": 2})["items"][0][
        "contributions"
    ][0]["positions"] == [0, 1]
    order = stop(client, t, {"path": ["gate"]})
    assert inventory(client, order)["pendingExternal"] == 4
    query(client, current, 403, "viewer")
    query(client, fixed, 403, "viewer")
    assert query(client, request(client, y), token="viewer")["result"] == [{"out": "b"}]


def test_workbench_and_restart(db):
    check_workbench_restart(db, "")


def test_mounted_workbench_and_restart(db):
    check_workbench_restart(db, "/unit/platform")


def check_workbench_restart(db, prefix):
    with running_server(db.settings, service_app, prefix=prefix) as api:
        x, _y, s, t, adopted, _grant, _second = setup(api, db)
        body = request(api, x)
        first = query(api, body, token="viewer")
        run = subprocess.run(
            ["node", str(Path(__file__).parents[1] / "workbench/tests/managed.cjs")],
            input=json.dumps(
                {
                    "base": str(api.base_url).rstrip("/"),
                    "x": x,
                    "sources": [s, t],
                    "content": adopted["content"],
                }
            ),
            check=False,
            capture_output=True,
            timeout=75,
            text=True,
            encoding="utf8",
        )
        assert run.returncode == 0, run.stderr
        refs = [first["deliveryRef"], *json.loads(run.stdout)]
    with running_server(db.settings, service_app) as api:
        assert len(set(refs)) == 3
        for ref in refs:
            assert get(api, "deliveries/" + ref, token="viewer")["providedMembers"] == 4
        assert trace(api, x, "dataset")["provided"] == 3
        assert query(api, body, token="viewer")["contents"] == first["contents"]


@pytest.mark.parametrize("stage", ["approval", "headers", "partial"])
def test_second_source_stop_at_boundary(client, db, monkeypatch, stage):
    x, y, _s, t, _adopted, _grant, _second = setup(client, db)
    body = request(client, x)
    old = query(client, body, token="viewer")
    original = JSONResponse.__call__
    orders = []

    async def interrupt(self, scope, receive, send):
        if not self.headers.get("X-Delivery-Ref"):
            return await original(self, scope, receive, send)
        if stage != "approval":
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": self.raw_headers,
                }
            )
        if stage == "partial":
            await send(
                {
                    "type": "http.response.body",
                    "body": self.body[:10],
                    "more_body": True,
                }
            )
        orders.append(await run_in_threadpool(stop, officer, t, {"position": 0}))
        if stage == "approval":
            return await original(self, scope, receive, send)
        await send(
            {
                "type": "http.response.body",
                "body": self.body[10:] if stage == "partial" else self.body,
            }
        )

    with (
        g.TestClient(service_app(db.settings)) as officer,
        monkeypatch.context() as patch,
    ):
        patch.setattr(JSONResponse, "__call__", interrupt)
        if stage == "approval":
            query(client, body, 403, "viewer")
        else:
            with pytest.raises(ConnectionError, match="delivery stopped"):
                query(client, body, token="viewer")
    page = inventory(client, orders[0])
    assert (
        page["matched"],
        page["provided"],
        page["pendingTransmission"],
        page["notSent"],
    ) == (2, 1, int(stage == "partial"), int(stage != "partial"))
    assert (
        get(client, "deliveries/" + old["deliveryRef"], token="viewer")["evidence"]
        == "L0"
    )
    query(client, body, 403, "viewer")
    query(client, request(client, y), token="viewer")


def test_only_second_processing_grant_changes(client, db):
    x, y, _s, _t, _adopted, grant, _second = setup(client, db)
    body = request(client, x)
    reply = query(client, body, token="viewer")
    g.change(
        client,
        grant,
        {
            "actions": ["process"],
            "includeIn": [x],
            "read": [["v"], ["gate"]],
            "recipient": "viewer",
            "disclose": VALUE,
            "internal": [QUALIFIER],
        },
    )
    query(client, body, 403, "viewer")
    assert not get(
        client,
        "capabilities",
        kind="dataset",
        target=x,
        token="viewer",
        operation="query",
    )["operations"]
    assert (
        trace(client, reply["deliveryRef"], "delivery")["items"][0]["contributions"][1][
            "grant"
        ]
        == grant
    )
    query(client, request(client, y), token="viewer")


def test_source_wide_block_and_unconfirmed(client, db):
    x, y, _s, _t, _adopted, _grant, second = setup(client, db)
    body = request(client, x)
    with db.transaction() as tx:
        tx.execute(
            "ALTER TABLE service.delivery ADD CONSTRAINT deny_confirmation CHECK (false)"
        )
    reply = query(client, body, token="viewer")
    order = stop(client, second["source"], kind="source")
    page = inventory(client, order)
    assert page["pendingTransmission"] == 1 and page["provided"] == 0
    assert page["items"][0]["deliveryRef"] == reply["deliveryRef"]
    query(client, body, 403, "viewer")
    query(client, request(client, y), token="viewer")


def test_fixed_positions_and_selection_identity(client, db):
    x, y, s, _t, adopted, _grant, _second = setup(client, db)
    old = request(client, x)
    content = adopted["content"]
    with db.transaction() as tx:
        ref = tx.execute(
            "SELECT id FROM governance.grant_record WHERE content_id=%s", (content,)
        ).fetchone()[0]
    g.change(client, str(ref), TARGET | {"positions": [0, 3]})
    fixed = request(client, content, "content")
    response = query(client, fixed, token="viewer")
    assert sorted(r["out"] for r in response["result"]) == ["a", "d"]
    evidence = trace(client, response["deliveryRef"], "delivery")["items"][0]
    assert evidence["providedPositions"] == [0, 3]
    assert [p["positions"] for p in evidence["contributions"]] == [[0], [1]]
    base = {
        "basis": "replace",
        "modelRevision": old["inputs"][0]["revision"],
        "requirement": adopted["requirement"],
        "expectedSelection": adopted["selection"],
    }
    changed = a.adopt(client, x, base, a.part(s, positions=[0]))
    query(client, old, 409, "viewer")
    back = a.adopt(
        client,
        x,
        base | {"expectedSelection": changed["selection"], "content": content},
    )
    assert back["selection"] != adopted["selection"]
    query(client, old, 409, "viewer")
    assert len(query(client, request(client, x), token="viewer")["result"]) == 4
    block = stop(client, content, {"position": 2}, "content")
    assert inventory(client, block)["matched"] == 1
    query(client, fixed, token="viewer")
    assert (
        get(
            client,
            "capabilities",
            kind="dataset",
            target=x,
            token="viewer",
            operation="query",
        )["operations"]
        == []
    )
    stop(client, x, kind="dataset")
    query(client, fixed, 403, "viewer")
    query(client, request(client, y), token="viewer")


def test_partitions_share_one_handoff(client, db):
    binding, model = a.setup(client, db)
    s = a.submit_values(client, binding, "abc")
    x, base = a.create(client, model, partitions=["north", "south"])
    a.permit(client, s, x, recipient="viewer", disclose=VALUE)
    g.grant(
        client,
        "dataset",
        x,
        TARGET | {"processor": {"subject": "user", "actor": "user", "role": "member"}},
        token="viewer",
    )
    authorize(client)
    for name, positions in (("north", [1]), ("south", [2, 0])):
        a.adopt(client, x, base | {"scopeKey": name}, a.part(s, positions=positions))
    body = request(client, x)
    response = query(client, body, token="viewer")
    assert len(response["contents"]) == 2 and len(response["result"]) == 3
    assert (
        get(client, "deliveries/" + response["deliveryRef"], token="viewer")["contents"]
        == response["contents"]
    )
    page = trace(client, x, "dataset")
    assert [page[k] for k in ("provided", "inputs", "contributions")] == [1, 2, 2]
    assert len(page["items"][0]["contributions"]) == 2
    block = stop(client, response["contents"][1]["content"], {"position": 0}, "content")
    assert inventory(client, block)["matched"] == 1
    query(client, body, 403, "viewer")
    spec = get(
        client,
        "capabilities",
        kind="dataset",
        target=x,
        scopeKey="north",
        token="viewer",
        operation="query",
    )
    assert query(
        client, body | {"inputs": spec["operations"][0]["inputs"]}, token="viewer"
    )["result"] == [{"out": "b"}]


def test_processing_disclosure_revoked_at_headers(client, db, monkeypatch):
    x, y, _, _, _, grant, _ = setup(client, db)
    body = request(client, x)
    fallback = request(client, y)
    original = JSONResponse.__call__
    attempts = []

    async def interrupt(self, scope, receive, send):
        if receipt := self.headers.get("X-Delivery-Ref"):
            attempts.append(receipt)
            await run_in_threadpool(
                g.change,
                officer,
                grant,
                {
                    "actions": ["process"],
                    "includeIn": [x],
                    "combineIn": [x],
                    "read": [["v"], ["gate"]],
                    "internal": [QUALIFIER],
                },
            )
        return await original(self, scope, receive, send)

    with (
        g.TestClient(service_app(db.settings)) as officer,
        monkeypatch.context() as patch,
    ):
        patch.setattr(JSONResponse, "__call__", interrupt)
        query(client, body, 403, "viewer")
    assert trace(client, attempts[0], "delivery")["notSent"] == 1
    query(client, body, 403, "viewer")
    query(client, fallback, token="viewer")


def test_unselected_and_describe_only(client, db):
    first, model = a.setup(client, db)
    x, base = a.create(client, model)
    g.grant(client, "dataset", x, TARGET, token="viewer")
    assert not get(
        client,
        "capabilities",
        target=x,
        kind="dataset",
        token="viewer",
        operation="query",
    )["operations"]
    get(client, "capabilities", target=x, kind="dataset", token="owner", status=404)
    s = a.submit_values(client, first, "ab")
    a.permit(client, s, x)
    ref = a.adopt(client, x, base, a.part(s))["content"]
    g.grant(client, "content", ref, {"describe": VALUE}, token="viewer")
    spec = get(
        client, "capabilities", target=ref, kind="content", dataset=x, token="viewer"
    )
    assert [op["operation"] for op in spec["operations"]] == ["describe"]
    assert (
        get(client, f"datasets/{x}/revisions/{ref}", token="viewer")["descriptor"]
        == spec["descriptor"]
    )
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM service.handoff").fetchone() == (0,)


def test_mixed_receipt_and_independent_ranges(client, db):
    binding, model = a.setup(client, db)
    source = submit(
        client,
        binding,
        [{"v": "a"}, {"v": 3}, {"v": "c", "extra": "?"}, {"v": "d"}],
        count=4,
    )
    ref = source["submission"]
    assert source["validCount"] == 2
    x, base = a.create(client, model)
    a.permit(client, ref, x, allowPartial=True, disclose=VALUE, recipient="viewer")
    g.grant(
        client,
        "submission",
        ref,
        {
            "actions": ["receipt"],
            "read": VALUE,
            "project": VALUE,
            "disclose": VALUE,
            "allowPartial": True,
            "recipient": "owner",
        },
        token="owner",
    )
    g.grant(
        client,
        "dataset",
        x,
        TARGET
        | {
            "processor": {"subject": "user", "actor": "user", "role": "member"},
            "allowPartial": True,
        },
        token="viewer",
    )
    assert (
        a.adopt(client, x, base, a.part(ref), status=409)["reason"]
        == "incomplete_batch"
    )
    changed = a.change(client, x, base, {"allowPartial": True})
    adopted = a.adopt(client, x, changed, a.part(ref, positions=[3]))
    assert adopted["memberCount"] == 1
    assert len(query(client, known(ref, ("v",)), token="owner")["result"]) == 2
    body = request(client, x)
    visible = query(client, body, token="viewer")
    assert visible["result"] == [{"out": "d"}] and visible["coverage"] == "partial"
    query(client, body | {"requireComplete": True}, 409, "viewer")
    with db.transaction() as tx:
        assert a.storage.unselected(tx, UUID(ref), 4) == (0, 1, 2)
        item = ingestion.get_submission(tx, g.A, UUID(ref))
        assert item.batch.conflicts[0].member == 1 and item.batch.unknown[0].member == 2


def test_order_across_batches(client, db):
    binding, model = a.setup(client, db, a.MODEL | {"ordered": True})
    x, base = a.create(client, model, rules={"orderedParts": True})
    s, t = [a.submit_values(client, binding, v) for v in ("ab", "cd")]
    for ref in (s, t):
        a.permit(client, ref, x, disclose=VALUE, recipient="viewer")
    adopted = a.adopt(
        client, x, base, a.part(s, positions=[1, 0]), a.part(t, 1, [1, 0])
    )
    p = TARGET | {"processor": {"subject": "user", "actor": "user", "role": "member"}}
    g.grant(client, "dataset", x, p, token="viewer")
    g.grant(client, "content", adopted["content"], p, token="viewer")
    for body in (request(client, x), request(client, adopted["content"], "content")):
        reply = query(client, body | {"limit": 3}, token="viewer")
        assert [r["out"] for r in reply["result"]] == ["b", "a", "d"]
        assert reply["descriptor"]["ordered"] and reply["truncated"]
