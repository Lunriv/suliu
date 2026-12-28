"""只用公开绑定构造请求。发现阶段不取正文，不创建检索、探索或交付事实。"""

from uuid import uuid4

from suliu import derived, operations, storage
from suliu.api import create_app
from suliu.computation import engine
from suliu.service_api import service_routes

from . import test_analytics as analysis
from . import test_analytics_exploration as exploration
from . import test_analytics_results as results
from . import test_analytics_virtual as virtual
from . import test_governance as governance
from . import test_retrieval as retrieval
from .permissions import grant
from .public_client import PublicClient
from .test_retrieval import TEXT, access, call, load, source
from .test_service import get

db = analysis.db
client = analysis.client
ACTIONS = ["search", "analyze", "explore", "evaluate"]


def options(client, **params):
    spec = get(client, "capabilities", **params)
    return {entry["operation"]: entry for entry in spec["operations"]}


def evaluation(entry, path):
    (item,) = entry["inputs"]
    return {
        "inputs": [item],
        "definition": {
            "inputs": [item["source"]],
            "nodes": [
                {
                    "key": "project",
                    "source": item["source"],
                    "ports": [{"key": "p", "outputs": [{"key": "v", "expr": path}]}],
                }
            ],
            "outputs": [{"key": "out", "source": {"node": "project", "port": "p"}}],
        },
        "outputs": [{"key": "out"}],
    }


def test_public_target_contracts_are_read_only_and_callable(client, db, monkeypatch):
    binding = analysis.numeric_source(
        client,
        actions=[*ACTIONS, "manage_budget"],
        fields={"body": TEXT, "when": analysis.TIME, "hidden": TEXT},
    )
    paths = [["id"], ["x"], ["body"], ["when"]]
    item, authority = load(
        client,
        binding,
        [
            {
                "id": i,
                "x": str(i),
                "body": "echo",
                "when": f"2025-01-0{i}T00:00:00Z",
                "hidden": "private",
            }
            for i in (1, 2)
        ],
        access(paths),
    )
    target = item["target"]["ref"]
    public = PublicClient(client, domain="A", credentials={"user": "user"})
    with monkeypatch.context() as patch:
        patch.setattr(storage, "open_read", exploration.forbid_read)
        patch.setattr(engine, "execute", exploration.forbid_read)
        patch.setattr(operations, "reserve", exploration.forbid_read)
        full = public.call("getCapabilities", target=target)
        assert "hidden" not in str(full) and "private" not in str(full)
        offers = {o["operation"]: o for o in full["operations"]}
        for name in ACTIONS:
            spec = public.call(
                "getCapabilities",
                target=target,
                revision=full["revision"],
                operation=name,
            )
            assert spec["operations"] == [offers[name]]
            assert offers[name]["inputs"][0]["revision"] == full["revision"]
            assert "current_authorization" in offers[name]["conditions"]
            assert "coverage" in offers[name]["conditions"]
        with db.transaction() as tx:
            assert tx.execute(
                """SELECT (SELECT count(*) FROM service.handoff),
                          (SELECT count(*) FROM analytics.exploration),
                          (SELECT count(*) FROM analytics.question),
                          (SELECT count(*) FROM runtime.meter),
                          (SELECT count(*) FROM storage.search_build)"""
            ).fetchone() == (0, 0, 0, 0, 0)
    search = offers["search"]
    rule = search["constraints"]
    assert rule["methods"] == ["full_text"] and rule["textPaths"] == [["body"]]
    query = public.binding(full, "search", kind=rule["kind"])
    request = {
        "kind": rule["kind"],
        "inputs": search["inputs"],
        "text": rule["textPaths"][0],
        "query": "echo",
    }
    assert len(public.call(query, **request)["result"]) == 2
    analyze = offers["analyze"]
    params = analyze["constraints"]["parameters"]
    assert params["describe"]["measure"] == [["x"]]
    assert params["trend"]["by"] == [["when"]]
    assert params["contribution"]["measure"] == [["x"]]
    answer = public.call(
        public.binding(full, "analyze"),
        inputs=analyze["inputs"],
        method="trend",
        measure=params["trend"]["measure"][0],
        by=params["trend"]["by"][0],
    )
    assert answer["counts"]["observed"] == 2
    explore = offers["explore"]
    assert "exploration_budget" in explore["conditions"]
    assert ["id"] not in explore["constraints"]["paths"]
    assert explore["constraints"]["explicitPaths"] == [["body"]]
    for unit in explore["constraints"]["budgetUnits"]:
        exploration.budget(client, unit, 10)
    screening = public.call(
        public.binding(full, "explore"),
        inputs=explore["inputs"],
        paths=explore["constraints"]["paths"],
    )
    assert screening["state"] == "observed"
    compute = offers["evaluate"]
    body = evaluation(compute, params["describe"]["measure"][0])
    for op, extra in [
        ("evaluate", {}),
        ("query", {"kind": compute["constraints"]["queryKind"]}),
    ]:
        measured = public.call(
            public.binding(full, "evaluate", op), evaluation=body, **extra
        )
        assert len(measured["outputs"][0]["rows"]) == 2
    governance.change(client, authority, {"describe": paths})
    assert set(options(client, target=target)) == {"describe"}
    public.call(query, **request, status=403)


def test_scope_coverage_and_field_roles_limit_each_operation(client):
    binding = analysis.numeric_source(client, actions=ACTIONS, fields={"body": TEXT})
    permissions = access([["x"]]) | {
        "describe": [["id"], ["x"], ["body"]],
        "read": [["x"], ["body"]],
        "expression": [["body"]],
        "disclose": [["x"], ["body"]],
    }
    rows = [{"id": 1, "x": "7", "body": "private"}]
    item, _ = load(client, binding, rows, permissions)
    target = item["target"]["ref"]
    offers = options(client, target=target)
    assert not options(client, target=target, operation="search")
    assert offers["analyze"]["fields"]["project"] == [["x"]]
    assert "trend" not in offers["analyze"]["constraints"]["methods"]
    assert offers["explore"]["constraints"]["paths"] == [["x"]]
    get(client, "capabilities", target=target, revision=uuid4(), status=409)
    get(client, "capabilities", target=target, purpose="other", status=404)
    grant(client, "domain", None, {"actions": ["explore"]}, token="viewer")
    get(
        client,
        "capabilities",
        target=target,
        token="viewer",
        operation="analyze",
        status=404,
    )
    grant(
        client,
        "submission",
        target,
        access([["body"]]) | {"recipient": "viewer"},
        token="viewer",
    )
    assert "explore" not in options(client, token="viewer")
    assert not set(ACTIONS) & options(client, target=target, token="viewer").keys()
    for terms, expected in (
        (access([["body"]]), 2),
        (access([["body"]]) | {"recipient": "viewer"}, 1),
    ):
        other, _ = load(client, binding, rows, terms, expected=expected)
        assert not set(ACTIONS) & options(client, target=other["target"]["ref"]).keys()


def test_file_route_changes_only_the_existing_query_binding(client, db):
    binding = source(client, {"body": TEXT}, ["search"])
    item, _ = load(
        client,
        binding,
        [{"body": "term"}],
        access([["body"]]) | {"actions": ["export", "verify_delivery"]},
    )
    target = item["target"]["ref"]
    original = options(client, target=target)
    app = create_app(
        db.settings,
        authenticate=governance.identify,
        routes=[service_routes(files=True)],
    )
    with governance.TestClient(app) as api:
        current = options(api, target=target)
        assert current["search"] == original["search"]
        assert current["query"]["bindings"] == [
            *original["query"]["bindings"],
            {"operationId": "downloadFile"},
        ]
        assert current["query"]["constraints"]["resume"] == "confirmed_volumes"
        body = {
            "kind": "search",
            "inputs": current["search"]["inputs"],
            "text": ["body"],
            "query": "term",
        }
        assert call(api, "queries", body)["result"][0]["text"] == "term"


def test_composite_key_and_array_child_do_not_become_measures_or_text(client):
    binding = source(
        client,
        {
            "id": retrieval.INT,
            "part": analysis.AMOUNT | {"required": True, "nullable": False},
            "nested": {
                "value": {
                    "type": "array",
                    "items": {"type": "object", "fields": {"note": TEXT}},
                }
            },
        },
        ACTIONS,
        key=[["id"], ["part"]],
    )
    item, _ = load(
        client,
        binding,
        [{"id": 1, "part": "5", "nested": [{"note": "a"}]}],
        access([["part"], ["nested", "note"]]),
    )
    offers = options(client, target=item["target"]["ref"])
    assert "search" not in offers and "explore" not in offers
    assert offers["analyze"]["constraints"]["parameters"] == {
        "frequency": {"measure": [["part"]]}
    }


def test_virtual_and_fixed_inputs_are_pinned_without_expansion(client, db, monkeypatch):
    current, content, *_ = virtual.virtual(client, db)
    dataset = current["target"]["ref"]
    grant(client, "content", content, access([["note"], ["x"]]))
    for params in (
        {"kind": "dataset", "target": dataset},
        {"kind": "content", "target": content, "dataset": dataset},
    ):
        with monkeypatch.context() as patch:
            patch.setattr(derived.Production, "evaluate", exploration.forbid_read)
            offers = options(client, **params)
        assert (
            offers["query"]["inputs"]
            == offers["search"]["inputs"]
            == offers["analyze"]["inputs"]
        )
        inputs = offers["search"]["inputs"]
        if params["kind"] == "dataset":
            assert inputs[0]["target"]["selections"]
        else:
            assert inputs[0]["target"]["dataset"] == dataset
        output = call(
            client,
            "queries",
            {"kind": "search", "inputs": inputs, "text": ["note"], "query": "plain"},
        )
        assert output["result"][0]["text"] == "plain"


def test_result_rebinds_for_analysis_and_evaluation_only_within_authority(
    client, monkeypatch
):
    ref, origin = results.retain(client)
    with monkeypatch.context() as patch:
        patch.setattr(engine, "execute", exploration.forbid_read)
        patch.setattr(storage, "open_read", exploration.forbid_read)
        offers = options(client, resultRef=ref)
        assert options(client, resultRef=ref, operation="analyze") == {
            "analyze": offers["analyze"]
        }
    assert not {"search", "explore"} & offers.keys()
    item = offers["analyze"]
    assert item["inputs"] == [results.result_input(ref)]
    assert item["constraints"]["maxFilters"] == 0
    path = item["constraints"]["parameters"]["describe"]["measure"][0]
    observed = call(
        client,
        "analyses",
        {"method": "describe", "measure": path, "inputs": item["inputs"]},
    )
    assert observed["result"]["mean"] == "12"
    body = evaluation(offers["evaluate"], path)
    assert (
        len(call(client, "evaluations", {"evaluation": body})["outputs"][0]["rows"])
        == 3
    )
    assert offers["take_result"]["bindings"] == [{"operationId": "takeResult"}]
    app = create_app(
        client.app.state.settings,
        authenticate=governance.identify,
        routes=[service_routes(files=True)],
    )
    with governance.TestClient(app) as api:
        claim = options(api, resultRef=ref, operation="take_result")["take_result"]
        assert claim["bindings"] == [{"operationId": "downloadFile"}]
        assert claim["inputs"] == offers["take_result"]["inputs"]
        assert (
            len(call(api, "deliveries", claim["inputs"][0])["outputs"][0]["rows"]) == 3
        )
    grant(client, "domain", None, {"actions": ACTIONS}, token="viewer")
    grant(
        client,
        "result",
        ref,
        access([path]) | {"recipient": "viewer", "maxMembers": 1},
        token="viewer",
    )
    limited = options(client, resultRef=ref, token="viewer")
    assert not (set(ACTIONS) | {"query", "take_result"}) & limited.keys()
    governance.change(client, origin, None)
    get(client, "capabilities", resultRef=ref, operation="analyze", status=404)


def test_named_call_does_not_grant_ad_hoc_evaluation(client):
    ref, _ = results.retain(client)
    grant(client, "domain", None, {"actions": ["register_computation"]}, token="viewer")
    grant(
        client,
        "result",
        ref,
        access([["display"]]) | {"recipient": "viewer"},
        token="viewer",
    )
    owner = options(client, resultRef=ref, operation="evaluate")["evaluate"]
    body = evaluation(owner, ["display"])
    registered = call(
        client,
        "computations",
        {"namespace": "n", "shortKey": "reuse", "definition": body["definition"]},
        201,
        "viewer",
    )
    grant(
        client,
        "calculation",
        registered["revision"],
        {"actions": ["call"]},
        token="viewer",
    )
    offers = options(client, resultRef=ref, token="viewer")
    assert "evaluate" not in offers
    named = offers["call"]
    assert {"operationId": "evaluate"} in named["bindings"]
    assert named["constraints"]["required"] == ["revision", "outputs"]
    rejected = call(client, "evaluations", {"evaluation": body}, 404, "viewer")
    assert rejected["reason"] == "not_found"
    fixed = {
        "inputs": named["inputs"],
        "revision": registered["revision"],
        "outputs": body["outputs"],
    }
    response = call(client, "evaluations", {"evaluation": fixed}, token="viewer")
    assert len(response["outputs"][0]["rows"]) == 3


def test_search_requires_a_visible_registered_space_and_extension(client, db):
    binding = source(
        client,
        {"body": TEXT, "space": TEXT, "vec": retrieval.VECTOR},
        ["search", "register_search_space"],
    )
    item, authority = load(
        client, binding, [{"body": "term", "space": "space-v1", "vec": ["1", "0"]}]
    )
    target = item["target"]["ref"]

    def search():
        return options(client, target=target, operation="search")["search"]

    assert search()["constraints"]["methods"] == ["full_text"]
    registered = call(
        client, "search-spaces", {"inputs": [item], "space": retrieval.CONTRACT}, 201
    )
    with db.transaction() as tx:
        enabled = tx.execute(
            "SELECT 1 FROM pg_extension WHERE extname='vector'"
        ).fetchone()
    if not enabled:
        assert search()["constraints"]["methods"] == ["full_text"]
        assert registered["space"] not in str(search())
    with db.transaction() as tx:
        retrieval.enable_vector(tx)
    offer = search()
    assert offer["constraints"]["methods"] == ["full_text", "vector", "hybrid"]
    (space,) = offer["constraints"]["vectorSpaces"]
    assert space["space"] == registered["space"] and space["dimensions"] == 2
    vector = {"space": space["space"], "values": [1, 0]}
    body = {
        "kind": "search",
        "inputs": offer["inputs"],
        "vector": vector,
        "text": ["body"],
        "query": "term",
    }
    assert call(client, "queries", body)["ranking"]["method"] == "hybrid"
    governance.change(client, authority, access([["body"], ["vec"]]))
    assert search()["constraints"]["methods"] == ["full_text"]
    assert registered["space"] not in str(search())
