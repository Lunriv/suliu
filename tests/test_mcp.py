"""T15 从独立 stdio 进程和原 HTTP 服务核对发现、实际交付与权限变化。"""

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from threading import Event
from unittest.mock import patch
from zipfile import ZipFile

import release
from suliu import Client
from suliu.api import create_app
from suliu.mcp import Server, serve
from suliu.service_api import service_routes

from . import test_analytics as analysis
from . import test_analytics_exploration as exploration
from . import test_analytics_results as results
from . import test_feedback as feedback
from . import test_governance as governance
from . import test_lineage as lineage
from . import test_runtime as runtime
from . import test_supply as supply
from .test_postgres import running_server
from .test_retrieval import TEXT, access, load
from .test_service import get, permissions, service_app

db = analysis.db
client = governance.client

META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}
INFO = {"name": "public-consumer", "version": "1"}


def rpc(method, params=None, ref=1):
    return {"jsonrpc": "2.0", "id": ref, "method": method, "params": params or {}}


def initialize(version="2025-11-25"):
    return rpc(
        "initialize",
        {"protocolVersion": version, "clientInfo": INFO, "capabilities": {}},
    )


def call(name, args, ref=2):
    return rpc(
        "tools/call",
        {"name": name, "arguments": args, "_meta": META},
        ref,
    )


def invoke(server, name, **arguments):
    reply = server.respond(call(name, arguments))
    assert "error" not in reply, reply
    result = reply["result"]
    assert not result["isError"], result
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result["structuredContent"]


def stdio(url, requests, *, token="user", flags=(), archive=None):
    env = os.environ | {
        "SULIU_API_URL": str(url),
        "SULIU_API_TOKEN": token,
        "SULIU_DOMAIN": "A",
        "SULIU_PURPOSE": "use",
    }
    # MCP 进程没有平台库或来源库的连接设置。
    for key in list(env):
        if key.startswith("SULIU_") and key not in {
            "SULIU_API_URL",
            "SULIU_API_TOKEN",
            "SULIU_DOMAIN",
            "SULIU_PURPOSE",
        }:
            del env[key]
    command = ["-I", str(archive)] if archive else ["-m", "suliu.mcp"]
    child = subprocess.run(
        [sys.executable, "-B", "-S", *command, *flags],
        input=b"".join(json.dumps(r).encode() + b"\n" for r in requests),
        capture_output=True,
        env=env,
        cwd=archive.parent if archive else Path(__file__).resolve().parents[1],
        timeout=45,
        check=True,
    )
    assert child.stderr == b""
    return [json.loads(line) for line in child.stdout.splitlines()]


def test_stdio_handshake_and_stateless_requests():
    replies = stdio(
        "http://localhost",
        [
            initialize(),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            rpc("ping", ref="legacy"),
            rpc("server/discover", {"_meta": META}, 3),
            rpc("ping", {"_meta": META}, 4),
            rpc(
                "ping",
                {"_meta": META | {"io.modelcontextprotocol/protocolVersion": "future"}},
                5,
            ),
            rpc("something/else", ref=6),
        ],
    )
    assert [r["id"] for r in replies] == [1, "legacy", 3, 4, 5, 6]
    assert replies[0]["result"]["protocolVersion"] == "2025-11-25"
    assert replies[1]["result"] == {}
    assert replies[2]["result"]["capabilities"] == {"tools": {}}
    assert replies[2]["result"]["cacheScope"] == "private"
    assert replies[2]["result"]["ttlMs"] == 0
    assert (
        replies[2]["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"]
        == "suliu"
    )
    assert replies[3]["result"]["resultType"] == "complete"
    assert replies[4]["error"]["code"] == -32022
    assert (
        replies[4]["error"]["data"]["supported"]
        == replies[2]["result"]["supportedVersions"]
    )
    assert replies[5]["error"]["code"] == -32601


def test_malformed_and_cancelled_messages_do_not_break_next_request():
    started, release = Event(), Event()

    class BlockingService:
        def respond(self, message):
            if message["id"] == 1:
                started.set()
                assert release.wait(3)
            if message["id"] == 3:
                raise KeyError("private field")
            return {"jsonrpc": "2.0", "id": message["id"], "result": {}}

    def stream():
        yield b"{\n"
        yield json.dumps(rpc("ping")).encode()
        assert started.wait(3)
        yield b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":1}}\n'
        release.set()
        yield b'{"jsonrpc":"2.0","method":"ping","id":NaN}\n'
        yield json.dumps(rpc("ping", ref=3)).encode()
        yield json.dumps(rpc("ping", ref=2)).encode()

    out = io.BytesIO()
    serve(BlockingService(), stream(), out)
    error, bad_number, invalid_contract, reply = map(
        json.loads, out.getvalue().splitlines()
    )
    assert error["error"]["code"] == bad_number["error"]["code"] == -32700
    assert invalid_contract["id"] == 3 and invalid_contract["error"]["code"] == -32603
    assert "private field" not in str(invalid_contract) and reply["id"] == 2


def test_stdio_scoped_query_delivery_and_lineage(db, tmp_path):
    archive = tmp_path / "独立入口 with spaces.pyz"
    release.mcp_archive(archive)
    with ZipFile(archive) as bundle:
        assert set(bundle.namelist()) == {
            "__main__.py",
            "LICENSE",
            "suliu/__init__.py",
            "suliu/client.py",
            "suliu/mcp_tools.py",
            "suliu/mcp.py",
        }
    with running_server(db.settings, service_app, prefix="/mounted/v1") as api:
        ref = governance.load_batch(api)
        grant = governance.grant(api, "submission", str(ref), permissions())["grant"]
        lineage.authorize(api)
        url = str(api.base_url)
        reader = Server(Client(url, "user", "A", "use"))
        entries = invoke(reader, "list_catalog_entries")["items"]
        (entry,) = entries
        target = entry["description"]["target"]
        hit = invoke(reader, "search_catalog", q="name")["items"][0]
        assert hit["target"]["ref"] == target
        fields = invoke(reader, "list_fields", target=target, path=["array", "x"])
        for invalid in ([], ["name", {}], [""]):
            bad = reader.respond(
                call("list_fields", {"target": target, "path": invalid})
            )
            assert bad["result"]["isError"]
        assert fields["items"][0]["path"] == ["array", "x"]
        assert "internal" not in str(fields)
        assert list(reader.client.search_catalog(q="name")) == [hit]
        assert (
            list(reader.client.list_fields(target=target, path=["array", "x"]))
            == fields["items"]
        )
        detail = invoke(reader, "get_capabilities", target=target)
        model = invoke(
            reader, "get_model_revision", target=target, rev=entry["revision"]
        )
        assert model["descriptor"] == detail["descriptor"]
        assert "internal" not in str(detail)
        op = next(o for o in detail["operations"] if o["operation"] == "query")
        body = {
            "inputs": op["inputs"],
            "projection": [{"key": "原样", "path": op["fields"]["project"][0]}],
            "filter": op["fields"]["filters"][0],
        }
        request = call("query_data", body, 3)
        del request["params"]["_meta"]
        _, listed, result, denied = stdio(
            url,
            [
                initialize("2025-06-18"),
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                rpc("tools/list", ref=2),
                request,
                call("query_data", body | {"purpose": "other"}, 4),
            ],
            archive=archive,
        )
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert "query_data" in names and "trace_lineage" not in names
        assert denied["result"]["isError"]
        content = result["result"]["structuredContent"]
        assert content["result"] == [{"原样": "second"}]
        receipt = content["deliveryRef"]
        with patch.object(
            reader.client, "_request", wraps=reader.client._request
        ) as request_http:
            assert invoke(reader, "verify_delivery", id=receipt)["evidence"] == "L0"
            assert request_http.call_count == 1
        viewer = Server(Client(url, "viewer", "A", "govern"))
        history = invoke(
            viewer,
            "trace_lineage",
            start={"target": {"kind": "delivery", "ref": receipt}},
            direction="backward",
            granularity="member",
        )
        assert history["items"][0]["providedPositions"] == [1]
        assert "withdraw" not in str(invoke(viewer, "get_capabilities"))
        assert viewer.respond(call("withdraw", {}))["error"]["code"] == -32602
        for extra in [
            {"feedback": {}},
            {"kind": "calculation"},
            {"domain": "B"},
            {"sql": "SELECT 1"},
            {"projection": [{"key": "x", "path": ["internal"]}]},
        ]:
            assert reader.respond(call("query_data", body | extra))["result"]["isError"]
        with db.transaction() as tx:
            assert tx.execute("SELECT count(*) FROM service.delivery").fetchone() == (
                1,
            )
        governance.change(api, grant, {"describe": [["name"]]})
        denied = reader.respond(call("query_data", body))["result"]
        assert denied["isError"] and denied["structuredContent"]["status"] == 403
        assert "query_data" not in str(
            reader.respond(rpc("tools/list", {"_meta": META}))
        )
        (anonymous,) = stdio(
            url, [rpc("tools/list", {"_meta": META})], token="not-a-real-user"
        )
        assert "error" in anonymous and "not-a-real-user" not in str(anonymous)


def test_discovered_search_analysis_and_access_loss(db):
    with running_server(db.settings, service_app) as api:
        binding = analysis.numeric_source(
            api,
            fields={"body": TEXT, "hidden": TEXT},
            actions=["analyze", "search", "adopt_finding", "explore", "manage_budget"],
        )
        item, authority = load(
            api,
            binding,
            [
                {
                    "id": 1,
                    "x": "9007199254740993.00001",
                    "body": "echo",
                    "hidden": "private",
                }
            ],
            access([["id"], ["x"], ["body"]]),
        )
        reader = Server(Client(str(api.base_url), "user", "A", "use"))
        spec = invoke(reader, "get_capabilities", target=item["target"]["ref"])
        assert "private" not in str(spec) and "hidden" not in str(spec)
        ops = {o["operation"]: o for o in spec["operations"]}
        args = {
            "inputs": ops["search"]["inputs"],
            "text": ops["search"]["constraints"]["textPaths"][0],
            "query": "echo",
        }
        rule = ops["analyze"]["constraints"]["parameters"]["describe"]
        measured = invoke(
            reader,
            "analyze_data",
            inputs=ops["analyze"]["inputs"],
            method="describe",
            measure=rule["measure"][0],
        )
        assert measured["counts"]["observed"] == 1
        assert len(invoke(reader, "search_data", **args)["result"]) == 1
        rule = ops["explore"]["constraints"]
        for unit in rule["budgetUnits"]:
            exploration.budget(api, unit, 10)
        explored = invoke(
            reader, "explore_data", inputs=ops["explore"]["inputs"], paths=rule["paths"]
        )
        assert explored["state"] == "observed"
        assert reader.respond(call("adopt_finding", {}))["error"]["code"] == -32602
        governance.change(api, authority, {"describe": [["body"]]})
        error = reader.respond(call("search_data", args))["result"]
        assert error["isError"] and error["structuredContent"]["status"] == 403
        assert error["structuredContent"]["requestRef"]


def test_feedback_requires_host_and_independent_permission(db):
    with running_server(db.settings, service_app) as api:
        source, contract, grant, _ = feedback.prepare(api)
        submitted = feedback.submit(
            api, source, [{"proof": feedback.observation(contract)}], count=1
        )
        ref = submitted["submission"]
        governance.grant(
            api,
            "submission",
            ref,
            {"read": feedback._PATHS, "project": feedback._PATHS},
        )
        request = call(
            "submit_feedback",
            {"id": ref, "items": [{"position": 0, "path": ["proof"]}]},
        )
        (blocked,) = stdio(api.base_url, [request])
        assert blocked["error"]["code"] == -32602
        listed, attached = stdio(
            api.base_url,
            [rpc("tools/list", {"_meta": META}), request],
            flags=["--feedback"],
        )
        assert "submit_feedback" in str(listed) and "reviewMaterial" not in str(listed)
        proof = attached["result"]["structuredContent"]["items"][0]["materialRef"]
        assert get(api, f"materials/{proof}")["status"] == "pending"
        governance.change(api, grant, {"actions": ["review_feedback"]})
        (blocked,) = stdio(api.base_url, [request], flags=["--feedback"])
        assert blocked["result"]["isError"]
        error = blocked["result"]["structuredContent"]
        assert (error["status"], error["reason"]) == (404, "not_found")
        assert ref not in str(error)


def test_published_ports_only_through_current_supply(db, client):
    _, _, dataset, _, one, _ = supply.setup(client, db)
    first = supply.publish(client, dataset, one["content"])
    with running_server(db.settings, service_app) as api:
        reader = Server(Client(str(api.base_url), "owner", "A", "use"))
        offered = invoke(reader, "get_capabilities")["supplies"][0]["description"]
        assert offered.pop("operationId") == "getCapabilities"
        offer = invoke(reader, "get_capabilities", **offered)
        query = next(o for o in offer["operations"] if o["operation"] == "query")
        port = query["ports"][0]
        source = port["input"]
        column = {"ordinal": source["ordinal"], "path": port["project"][0]}
        answer = invoke(
            reader,
            "query_published_data",
            inputs=[source, source | {"role": "other"}],
            projection=[
                column | {"role": r, "key": r} for r in [source["role"], "other"]
            ],
        )
        assert len(answer["outputs"]) == 2
        proof = invoke(reader, "verify_delivery", id=answer["deliveryRef"])
        assert proof["supplySelection"] == first["selection"]
        assert len(proof["ports"]) == 2


def test_task_reference_requires_a_separate_result_delivery(db, client):
    runtime.enable(client)
    ticket = runtime.submit(client, runtime.scheduled("value"))
    with running_server(db.settings, service_app) as api:
        reader = Server(Client(str(api.base_url), "user", "A", "use"))
        info = invoke(reader, "get_task", id=ticket["taskRef"])
        ref = info["outputs"][0]["resultRef"]
        assert invoke(reader, "describe_result", ref=ref)["state"] == "available"
        assert invoke(reader, "fetch_result", resultRef=ref)["deliveryRef"]


def test_finding_preserves_revision_and_evidence(db, client):
    ref, _ = results.retain(client)
    assessment = analysis.analyze(
        client, results.result_input(ref), measure="display", criterion=analysis.RULE
    )
    approved = analysis.issue(
        client, [analysis.member(analysis.assess(client, assessment))]
    )
    expected = analysis.finding(client, approved)
    with running_server(db.settings, service_app) as api:
        reader = Server(Client(str(api.base_url), "user", "A", "use"))
        reported = invoke(
            reader, "get_finding", id=approved["findingRef"], rev=approved["revision"]
        )
        assert reported.pop("deliveryRef") != expected.pop("deliveryRef")
        assert reported == expected


def test_archive_profiles_lineage_and_value_with_public_bindings(db, tmp_path):
    from .test_service import known, query

    archive = tmp_path / "suliu-mcp.pyz"
    release.mcp_archive(archive)
    with running_server(db.settings, service_app) as api:
        binding = analysis.numeric_source(
            api, actions=[*exploration.ACTIONS, "trace", "export_lineage"]
        )
        item, right = analysis.batch(api, binding, 1, [8, 10])
        for unit in ("observations", "evaluations"):
            exploration.budget(api, unit, 10)
        source = item["target"]["ref"]
        sent = query(api, known(source, ("x",)))
        claim = analysis.analyze(api, item, criterion=analysis.RULE)
        issued = analysis.issue(api, [analysis.member(claim)])
        actual = analysis.finding(api, issued)

        def requests(*batch, token="user"):
            return stdio(api.base_url, list(batch), token=token, archive=archive)

        listing = rpc("tools/list", {"_meta": META})
        tools, spec = requests(listing, call("get_capabilities", {"target": source}))
        names = {"export_lineage", "get_finding_value", "profile_data"}
        assert names <= {t["name"] for t in tools["result"]["tools"]}
        profile = next(
            op
            for op in spec["result"]["structuredContent"]["operations"]
            if op["operation"] == "profile"
        )
        args = {"inputs": profile["inputs"], "paths": [["x"]]}
        export = call("export_lineage", {"deliveryRef": sent["deliveryRef"]}, 3)
        check = call(
            "get_finding_value",
            {
                "id": issued["findingRef"],
                "rev": issued["revision"],
                "deliveryRef": actual["deliveryRef"],
            },
            4,
        )
        results = requests(call("profile_data", args), export, check)
        data, lineage_out, value = [r["result"]["structuredContent"] for r in results]
        assert data["current"]["fields"][0]["mean"] == "9"
        assert lineage_out["events"][1]["eventType"] == "COMPLETE"
        assert value["delivered"] == "verified" and value["outcome"] == "unknown"
        (viewer,) = requests(listing, token="viewer")
        assert names.isdisjoint({t["name"] for t in viewer["result"]["tools"]})
        governance.change(api, right, None)
        for r in requests(call("profile_data", args), export, check):
            assert r["result"]["isError"] and source not in str(r)


def test_stdio_exports_only_explicitly_registered_destinations(db, tmp_path):
    from . import test_lineage_export as bound

    archive = tmp_path / "suliu-mcp.pyz"
    release.mcp_archive(archive)
    with running_server(db.settings, service_app) as api:
        _, sent, sink = bound.setup_destination(api)
        bound.bind(api, sent, sink)
        listing, original, linked = stdio(
            api.base_url,
            [
                rpc("tools/list", {"_meta": META}),
                call("export_lineage", {"deliveryRef": sent}, 2),
                call(
                    "export_lineage", {"deliveryRef": sent, "output": "destination"}, 3
                ),
            ],
            archive=archive,
        )
        tools = {t["name"]: t for t in listing["result"]["tools"]}
        assert "bind_delivery_destination" not in tools
        assert "output" in tools["export_lineage"]["inputSchema"]["properties"]
        assert sink not in str(original) and "sink-7" not in str(original)
        assert original["result"]["structuredContent"] == bound.export(api, sent)
        expected = bound.export(api, sent, output="destination")
        assert linked["result"]["structuredContent"] == expected
        assert expected["events"][1]["outputs"][0]["name"] == "sink-7"


def test_declared_names_and_variants_survive_openapi_component_rename(settings):
    from suliu.service_api import _binding

    client = Client("http://localhost", "user", "A", "use")
    spec = create_app(settings).openapi()
    client.contract = spec
    actions = [
        "catalog",
        "catalog_search",
        "catalog_fields",
        "describe",
        "query",
        "search",
        "verify_result",
        "analyze",
        "explore",
        "profile",
        "verify_delivery",
        "trace",
        "export_lineage",
        "inspect_work",
        "submit_feedback",
    ]
    root = {"operations": [_binding(a) for a in actions], "supplies": [{}]}
    server = Server(client, feedback=True)
    with patch.object(client, "capabilities", return_value=root):

        def schema():
            response = server.respond(rpc("tools/list", {"_meta": META}))["result"]
            assert response["cacheScope"] == "private" and response["ttlMs"] == 0
            return {tool["name"]: tool["inputSchema"] for tool in response["tools"]}

        previous = schema()
        assert set(previous) == {
            "get_capabilities",
            "list_catalog_entries",
            "search_catalog",
            "list_fields",
            "get_model_revision",
            "query_data",
            "query_published_data",
            "fetch_result",
            "describe_result",
            "search_data",
            "analyze_data",
            "profile_data",
            "explore_data",
            "get_finding",
            "get_finding_value",
            "verify_delivery",
            "trace_lineage",
            "export_lineage",
            "get_task",
            "submit_feedback",
        }
        for path in spec["paths"].values():
            if "post" not in path:
                continue
            operation = path["post"]
            if operation["operationId"] not in {
                "query",
                "trace",
                "analyze",
                "explore",
                "profileData",
                "exportLineage",
                "attachMaterials",
            }:
                continue
            request = operation["requestBody"]["content"]["application/json"]["schema"]
            if "anyOf" in request:
                request["oneOf"] = request.pop("anyOf")
            definitions = spec["components"]["schemas"]
            for option in request.get("oneOf", [request]):
                name = option["$ref"].split("/")[-1]
                alias = "Public" + name
                definitions[alias] = definitions.pop(name)
                option["$ref"] = "#/components/schemas/" + alias
        assert schema() == previous
        with patch.object(client, "call", return_value={}) as downstream:
            invoke(server, "fetch_result", resultRef="ref")
            assert downstream.call_args.kwargs["body"] == {
                "kind": "result",
                "resultRef": "ref",
            }
            invoke(server, "search_data", inputs=[])
            assert downstream.call_args.kwargs["body"] == {
                "kind": "search",
                "inputs": [],
            }


def service_only(settings):
    return create_app(
        settings, authenticate=governance.identify, routes=[service_routes()]
    )


def test_mounted_routes_bound_http_and_mcp_discovery(client, db):
    ref = governance.load_batch(client)
    governance.grant(client, "submission", str(ref), permissions())
    governance.grant(client, "domain", None, {"actions": ["trace"]})
    assert "trace" in {
        op["operation"] for op in get(client, "capabilities")["operations"]
    }
    with running_server(db.settings, service_only) as api:
        reader = Client(str(api.base_url), "user", "A", "use")
        for spec in (reader.capabilities(), reader.capabilities(target=ref)):
            assert all(
                reader.supports(b["operationId"])
                for item in spec["operations"]
                for b in item["bindings"]
            )
        assert reader.capabilities(operation="trace")["operations"] == []
        result = Server(reader).respond(rpc("tools/list", {"_meta": META}))["result"]
        names = {tool["name"] for tool in result["tools"]}
        assert "query_data" in names and "trace_lineage" not in names
        assert result["cacheScope"] == "private" and result["ttlMs"] == 0


def test_nested_and_hidden_routes_preserve_catalog_and_query(settings):
    from fastapi import APIRouter

    routes = service_routes()
    for route in routes.routes:
        if route.operation_id == "verifyDelivery":
            route.include_in_schema = False
    nested = APIRouter()
    nested.include_router(routes)
    for router in (routes, nested):
        app = create_app(settings, routes=[router])
        advertised = {
            op["operationId"]
            for methods in app.openapi()["paths"].values()
            for op in methods.values()
        }
        assert app.state.operation_ids == advertised
        assert {"query", "listCatalog"} <= advertised
        assert "verifyDelivery" not in advertised
