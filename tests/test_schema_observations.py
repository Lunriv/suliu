"""外部结构观察与来源绑定。独立于内容、正式模型及授权的实际持有。"""

import json
from uuid import uuid4

from suliu import Client
from suliu.ingress import record_observation, submit_rows

from . import test_governance as g
from .test_postgres import running_server
from .test_registry import FLAT, FLAT_ROW, A, B, contract, draft, issue, model_app
from .test_service import get, known, query
from .test_sources import allow_submit, submit

db = g.db
client = g.client

ROOT = "schema-observations"
OBSERVATION = {
    "namespace": "upstream",
    "objectKey": "uncommitted",
    "kind": "view",
    "observedAt": "2026-01-01T09:15:00+08:00",
    "coverage": "complete",
    "fields": [
        {
            "path": ["n"],
            "nativeType": "numeric(8,2)",
            "precision": 8,
            "scale": 2,
            "type": "decimal",
            "nativeId": "4",
            "unit": "u",
            "dimension": "d",
            "nullable": False,
        },
        {"path": ["foreign.key"], "nativeType": "raw"},
    ],
}


def permit(client, domain=A, extras=(), purpose="register"):
    return g.grant(
        client,
        "domain",
        None,
        {"actions": ["manage_source_metadata", *extras]},
        domain,
        token="owner",
        purpose=purpose,
    )


def observation(client, data=OBSERVATION, *, domain=A, token="owner", status=201):
    return g.post(
        client, ROOT, {"observation": data}, domain, token=token, status=status
    )


def view(client, ref="", **params):
    return get(
        client,
        ROOT + ("/" + ref if ref else ""),
        token="owner",
        purpose="register",
        scope="batch",
        **params,
    )


def test_before_registration_and_access_revocation(client, db):
    observation(client, status=403)
    grant = permit(client)
    saved = observation(client)
    ref = saved["observationRef"]
    assert saved["observation"]["fields"] == OBSERVATION["fields"]
    assert view(client, ref)["observation"]["objectKey"] == "uncommitted"
    assert view(client, ref, includeBindings=True)["bindings"] == []
    assert view(client)["items"][0]["observationRef"] == ref
    assert not get(client, "catalog", token="owner", purpose="register")["items"]
    for wrong in (
        {"token": "viewer", "purpose": "register"},
        {"token": "owner", "purpose": "use"},
    ):
        response = get(client, ROOT + "/" + ref, status=403, **wrong)
        assert "uncommitted" not in str(response)
    permit(client, B)
    view(client, ref, domain="B", status=404)
    assert not view(client, domain="B")["items"]
    operations = get(client, "capabilities", token="owner", purpose="register")[
        "operations"
    ]
    assert {
        binding["operationId"] for op in operations for binding in op["bindings"]
    } == {
        "getSchemaObservation",
        "listSchemaObservations",
        "recordSchemaObservation",
        "compareSchemaObservations",
    }
    with db.transaction() as tx:
        for table in (
            "model.definition",
            "ingestion.source",
            "ingestion.submission",
            "storage.dataset",
            "service.handoff",
        ):
            assert tx.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        who, when = tx.execute(
            "SELECT evidence->'identity'->>'subject',recorded_at FROM ingestion.schema_observation"
        ).fetchone()
        assert who == "owner" and when.tzinfo
    g.change(client, grant["grant"], None)
    view(client, ref, status=403)
    observation(client, status=403)


def test_bounded_history_and_changed_filters(client, db):
    permit(client)
    ids = []
    for i in (2, 4, 1):
        ids.append(
            observation(
                client, OBSERVATION | {"observedAt": f"2026-01-0{i}T00:00:00Z"}
            )["observationRef"]
        )
    (only,) = view(client)["items"]
    assert only["observationRef"] == ids[1]
    other = observation(client, OBSERVATION | {"objectKey": "second"})["observationRef"]
    first = view(client, limit=1)
    assert first["items"][0]["observationRef"] == ids[1]
    later = observation(client, OBSERVATION | {"observedAt": "2026-02-01T00:00:00Z"})[
        "observationRef"
    ]
    second = view(client, cursor=first["nextCursor"])
    assert second["items"][0]["observationRef"] == other and not second["nextCursor"]
    assert [
        r["observationRef"]
        for r in view(client, history=True, objectKey="uncommitted")["items"]
    ] == [later, ids[1], ids[0]]
    view(client, cursor=first["nextCursor"], history=True, status=409)
    view(client, cursor="bad", status=409)
    assert view(client, namespace="other")["items"] == []


def test_diff_uses_declared_identity_and_actual_coverage(client, db):
    permit(client)
    first = observation(client)
    partial = OBSERVATION | {
        "coverage": "partial",
        "observedAt": "2026-03-01T00:00:00Z",
        "fields": [
            OBSERVATION["fields"][0] | {"path": ["changed"]},
            {"path": ["new"], "nativeType": "bool", "type": "boolean"},
        ],
    }
    second = observation(client, partial)
    compare = ROOT + "/" + second["observationRef"] + "/comparisons"
    changes = g.post(client, compare, {"previous": first["observationRef"]})["changes"]
    assert [x["change"] for x in changes] == ["renamed", "added", "unobserved"]
    assert changes[0]["before"]["path"] == ["n"]
    third = observation(client, partial | {"coverage": "complete"})
    changes = g.post(
        client,
        ROOT + "/" + third["observationRef"] + "/comparisons",
        {"previous": first["observationRef"]},
    )["changes"]
    assert changes[-1]["change"] == "removed"
    different = observation(client, OBSERVATION | {"namespace": "another"})
    g.post(client, compare, {"previous": different["observationRef"]}, status=409)
    g.post(client, compare, {"previous": str(uuid4())}, status=404)
    g.post(client, compare, {}, status=422)
    for invalid in (
        {"sample": "content"},
        {"connection": "not-a-platform-input"},
        {"fields": [{"path": ["v"], "nativeType": "text", "example": "not-a-value"}]},
        {"observedAt": "2026-02-01"},
        {"fields": [*OBSERVATION["fields"], OBSERVATION["fields"][0]]},
        {
            "fields": [
                *OBSERVATION["fields"],
                {"path": ["z"], "nativeId": "4", "nativeType": "new"},
            ]
        },
    ):
        observation(client, OBSERVATION | invalid, status=422)


def test_observation_without_inferred_type_preserves_native_ids(client, db):
    permit(client)
    fields = [{"path": [f"column{i}"], "nativeType": "opaque"} for i in range(60)]
    initial = OBSERVATION | {"nativeId": "persistent", "fields": fields}
    first = observation(client, initial)
    latest = observation(
        client, initial | {"observedAt": "2026-05-01T00:00:00Z", "objectKey": "renamed"}
    )
    assert view(client, latest["observationRef"])["observation"]["fields"] == fields
    assert view(client, objectKey="uncommitted")["items"] == []
    assert (
        view(client, history=True, objectKey="uncommitted")["items"][0][
            "observationRef"
        ]
        == first["observationRef"]
    )
    assert len(view(client)["items"]) == 1
    observation(
        client,
        initial | {"fields": [{"path": ["x"], "nativeType": "q", "sample": "private"}]},
        status=422,
    )
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT count(*) FROM ingestion.schema_observation"
        ).fetchone() == (2,)


def prepare(client):
    permit(client, extras=["register", "register_source"])
    model = g.post(client, "definitions", draft(FLAT), status=201)

    def sign(result, actions):
        permit = g.grant(
            client,
            "revision",
            result["revision"],
            {"actions": actions},
            token="owner",
            purpose="register",
        )
        issue(client, result)
        return permit["grant"]

    grant = sign(model, ["issue", "bind", "describe_revision"])
    source_contract = g.post(
        client, "definitions", contract(model["revision"]), status=201
    )
    sign(source_contract, ["issue", "bind"])
    return model["revision"], source_contract["revision"], grant


def binding_data(agreement, first, second):
    return {
        "sourceKey": "input",
        "protocol": "json",
        "expectedRevision": None,
        "contractRevision": agreement,
        "observationRefs": [first, second],
        "fieldMappings": [{"observationRef": first, "path": ["n"], "target": ["n"]}],
    }


def test_binding_and_mapping_history_is_authorized(client, db):
    model, agreement, grant = prepare(client)
    first = observation(client)["observationRef"]
    second = observation(client, OBSERVATION | {"objectKey": "nearby"})[
        "observationRef"
    ]
    result = g.post(
        client, ROOT + "/" + first + "/comparisons", {"modelRevision": model}
    )
    assert [f["status"] for f in result["correspondence"]] == ["compatible", "unmapped"]
    assert result["missingModelFields"] == [["id"], ["t"], ["tag"]]
    narrower = observation(
        client,
        OBSERVATION
        | {
            "objectKey": "different-scale",
            "fields": [
                OBSERVATION["fields"][0] | {"nativeType": "numeric(8,3)", "scale": 3}
            ],
        },
    )
    result = g.post(
        client,
        ROOT + "/" + narrower["observationRef"] + "/comparisons",
        {"modelRevision": model},
    )
    assert result["correspondence"][0]["status"] == "review"
    data = binding_data(agreement, first, second)
    binding = g.post(client, "sources", data, status=201)
    source = binding["source"]
    allow_submit(client, binding)
    item = submit(client, binding, [FLAT_ROW], count=1)
    ref = item["submission"]
    query(client, known(ref, ("n",)), status=404)
    g.grant(
        client,
        "source",
        source,
        {"actions": ["rebind"]},
        token="owner",
        purpose="register",
    )
    replacement = {
        "expectedRevision": 1,
        "contractRevision": agreement,
        "observationRefs": [first],
    }
    endpoint = "sources/" + source + "/bindings"
    g.post(
        client, endpoint, replacement | {"observationRefs": [str(uuid4())]}, status=404
    )
    assert g.post(client, endpoint, replacement, status=201)["bindingRevision"] == 2
    g.post(client, endpoint, replacement, status=409)
    recent, prior = view(client, first, includeBindings=True)["bindings"]
    assert (recent["source"], recent["bindingRevision"]) == (source, 2)
    assert prior["fieldMappings"] == [{"path": ["n"], "target": ["n"]}]
    assert prior["modelRevision"] == model
    assert (
        view(client, second, includeBindings=True)["bindings"][0]["bindingRevision"]
        == 1
    )
    g.change(client, grant, {"actions": ["bind"]})
    assert view(client, first, includeBindings=True)["bindings"] == [
        {"source": source, "bindingRevision": i} for i in (2, 1)
    ]
    denied = g.post(
        client,
        ROOT + "/" + first + "/comparisons",
        {"modelRevision": model},
        status=404,
    )
    assert "foreign.key" not in str(denied)
    g.post(client, "sources", data | {"sourceKey": "not-mapped"}, status=404)
    with db.transaction() as tx:
        assert tx.execute(
            "SELECT binding_revision FROM ingestion.submission"
        ).fetchone() == (1,)
        assert tx.execute(
            "SELECT count(*) FROM ingestion.binding_observation"
        ).fetchone() == (3,)


def test_cross_domain_and_invalid_field_mapping_roll_back(client, db):
    _, agreement, _ = prepare(client)
    permit(client, B)
    foreign = observation(client, domain=B)["observationRef"]
    first = observation(client)["observationRef"]
    second = observation(client, OBSERVATION | {"objectKey": "additional"})[
        "observationRef"
    ]
    data = binding_data(agreement, first, second)
    field = data["fieldMappings"][0]
    for edit, status in [
        ({"observationRefs": [first, foreign]}, 404),
        ({"observationRefs": [second]}, 422),
        ({"fieldMappings": [field | {"path": ["missing"]}]}, 409),
        ({"fieldMappings": [field | {"target": ["missing"]}]}, 409),
        ({"fieldMappings": [field, field]}, 409),
        ({"observationRefs": [first, first]}, 422),
    ]:
        g.post(client, "sources", data | edit, status=status)
    with db.transaction() as tx:
        for table in (
            "ingestion.binding_observation",
            "ingestion.source",
            "ingestion.binding",
        ):
            assert tx.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
    g.post(client, "sources", data, status=201)


def test_binding_and_observation_permissions_do_not_imply_each_other(client, db):
    permit(client, purpose="capture")
    ref = g.post(
        client, ROOT, {"purpose": "capture", "observation": OBSERVATION}, status=201
    )["observationRef"]
    binding = g.setup_source(client, A, FLAT)
    agreement = binding["contractRevision"]
    body = {
        "sourceKey": "next",
        "protocol": "json",
        "expectedRevision": None,
        "contractRevision": agreement,
        "observationRefs": [ref],
    }
    g.post(client, "sources", body, status=404)
    g.post(client, "sources", body | {"observationRefs": [str(uuid4())]}, status=404)
    g.post(client, "sources", body | {"purpose": "capture"}, status=404)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM ingestion.source").fetchone() == (1,)
        assert tx.execute(
            "SELECT count(*) FROM ingestion.binding_observation"
        ).fetchone() == (0,)


def test_field_identity_is_independent_of_name_and_semantics(client, db):
    permit(client)
    first = observation(client)
    second = observation(
        client,
        OBSERVATION
        | {
            "observedAt": "2026-01-03T00:00:00Z",
            "fields": [
                OBSERVATION["fields"][0] | {"unit": "u2", "meaning": "new"},
                OBSERVATION["fields"][1] | {"path": ["new.path"]},
            ],
        },
    )
    diff = g.post(
        client,
        ROOT + "/" + second["observationRef"] + "/comparisons",
        {"previous": first["observationRef"]},
    )
    assert [e["change"] for e in diff["changes"]] == ["changed", "added", "removed"]
    assert diff["changes"][0]["after"]["unit"] == "u2"
    reverse = ROOT + "/" + first["observationRef"] + "/comparisons"
    g.post(client, reverse, {"previous": second["observationRef"]}, status=409)
    assert (
        view(client, first["observationRef"])["observation"]["fields"]
        == OBSERVATION["fields"]
    )


def test_http_adapter_and_existing_batch(db):
    with running_server(db.settings, model_app) as api:
        _, agreement, _ = prepare(api)
        program = Client(str(api.base_url), "owner", "A", "register")
        ref = record_observation(program, OBSERVATION)["observationRef"]
        result = program.call(
            "registerSource",
            body={
                "sourceKey": "from-adapter",
                "contractRevision": agreement,
                "expectedRevision": None,
                "protocol": "json",
                "observationRefs": [ref],
            },
        )
        allow_submit(api, result)
        receipt = submit_rows(
            Client(str(api.base_url), "owner", "A", "send"),
            result["source"],
            result["bindingRevision"],
            [FLAT_ROW],
            expected_count=1,
        )
        g.grant(
            api,
            "submission",
            receipt["submission"],
            {
                "actions": ["list"],
                "describe": [["n"]],
                "read": [["n"]],
                "project": [["n"]],
                "disclose": [["n"]],
                "recipient": "user",
            },
        )
        reply = query(api, known(receipt["submission"], ("n",)))
        assert reply["result"] == [{"c0": "20.00"}] and "deliveryRef" in reply
        assert "uncommitted" not in json.dumps(reply)
