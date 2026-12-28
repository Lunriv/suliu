"""导出只使用获准查证的实际交付。外部事件与内部对应依据分开。"""

import json
from concurrent.futures import ThreadPoolExecutor

from . import test_files as f
from . import test_governance as g
from . import test_lineage as l
from . import test_managed as m
from .test_service import USE, get, known, query

base_db = m.base_db
db = m.db
client = g.client
file_app = f.file_app
api = f.api
FIELDS = [["name"], ["flag"]]
RIGHTS = {k: FIELDS for k in ("read", "describe", "project", "disclose")} | {
    "actions": ["verify_delivery"],
    "recipient": "user",
    "filters": [l.FILTER],
}


def authorize(api, *, token="user", actions=("trace", "export_lineage")):
    return g.grant(api, "domain", None, {"actions": actions}, token=token)


def setup(api):
    ref = str(g.load_batch(api))
    authorize(api)
    g.grant(api, "submission", ref, RIGHTS)
    data = query(api, known(ref, ("name",)) | {"filter": l.FILTER, "distinct": True})
    return ref, data["deliveryRef"]


def export(api, ref, *, output=None, **options):
    return l.post(
        api,
        "lineage-exports",
        {"deliveryRef": ref} | ({"output": output} if output else {}),
        ctx=options.pop("ctx", USE),
        token=options.pop("token", "user"),
        **options,
    )


def observed(
    api, *, manage=True, model_access=True, ambiguous=False, destination=False
):
    from . import test_schema_observations as o

    model, agreement, _ = o.prepare(api)
    report = o.OBSERVATION | {
        "namespace": "alpha/edge",
        "nativeId": "view-123",
        "fields": [
            {"path": ["left.n"], "nativeType": "numeric"},
            {"path": ["left", "n"], "nativeType": "integer"},
            {"path": ["private"], "nativeType": "text"},
        ],
    }
    observation = o.observation(api, report)["observationRef"]
    mappings = [
        {"observationRef": observation, "path": path, "target": [field]}
        for path, field in [
            (["left.n"], "n"),
            (["left", "n"], "id"),
            (["private"], "tag"),
        ]
    ]
    refs = [observation]
    if ambiguous:
        other = o.observation(
            api, report | {"nativeId": "view-123" if ambiguous == "same" else "other"}
        )["observationRef"]
        refs.append(other)
        mappings.append({"observationRef": other, "path": ["left.n"], "target": ["n"]})
    binding = g.post(
        api,
        "sources",
        {
            "sourceKey": "observed",
            "protocol": "json",
            "expectedRevision": None,
            "contractRevision": agreement,
            "observationRefs": refs,
            "fieldMappings": mappings,
        },
        status=201,
    )
    o.allow_submit(api, binding)
    ref = o.submit(api, binding, [o.FLAT_ROW], count=1)["submission"]
    authorize(
        api,
        actions=["trace", "export_lineage"]
        + (["manage_source_metadata"] if manage else [])
        + (["bind_delivery_destination"] if destination else []),
    )
    if model_access:
        g.grant(api, "revision", model, {"actions": ["describe_revision"]})
    paths = [["id"], ["n"]]
    g.grant(
        api,
        "submission",
        ref,
        {k: paths for k in ("read", "describe", "project", "disclose")}
        | {"recipient": "user", "actions": ["verify_delivery"]},
    )
    result = query(api, known(ref, ("id",), ("n",)))
    return ref, result["deliveryRef"], observation


DESTINATION_RIGHTS = [
    "trace",
    "export_lineage",
    "manage_source_metadata",
    "bind_delivery_destination",
]
MAPPINGS = [
    {"path": ["c0"], "externalPath": ["left.n"]},
    {"path": ["c1"], "externalPath": ["left", "n"]},
]


def setup_destination(api, *, actions=DESTINATION_RIGHTS):
    from . import test_schema_observations as o

    ref = str(g.load_batch(api))
    g.grant(api, "submission", ref, RIGHTS)
    if actions is not None:
        authorize(api, actions=actions)
    o.permit(api, purpose="observe")
    sink = destination_observation(api, destination_schema())
    sent = query(api, known(ref, ("name",), ("flag",)))
    return ref, sent["deliveryRef"], sink


def destination_observation(api, schema, domain=g.A):
    return g.post(
        api,
        "schema-observations",
        {"purpose": "observe", "observation": schema},
        domain,
        status=201,
    )["observationRef"]


def destination_schema():
    from . import test_schema_observations as o

    return o.OBSERVATION | {
        "namespace": "target/zone",
        "nativeId": "sink-7",
        "fields": [
            {"path": ["left.n"], "nativeType": "text"},
            {"path": ["left", "n"], "nativeType": "text"},
        ],
    }


def bind(
    api,
    delivery,
    observation,
    *,
    version="rev/15",
    fields=MAPPINGS,
    status=201,
    token="user",
):
    return l.post(
        api,
        "delivery-destinations",
        {
            "deliveryRef": delivery,
            "observationRef": observation,
            "datasetVersion": version,
            "fieldMappings": fields,
        },
        ctx=USE,
        token=token,
        status=status,
    )


def test_destination_follows_registered_output_without_implying_receipt(client):
    ref, sent, sink = setup_destination(client)
    (op,) = get(client, "capabilities", operation="bind_delivery_destination")[
        "operations"
    ]
    assert op["bindings"][0]["operationId"] == "bindDeliveryDestination"
    prior = export(client, sent)
    assert (
        export(client, sent, output="destination", status=409)["reason"]
        == "destination_not_bound"
    )
    assert bind(client, sent, sink) == {
        "deliveryRef": sent,
        "observationRef": sink,
        "datasetVersion": "rev/15",
    }
    assert (
        bind(client, sent, sink, version="new", status=409)["reason"]
        == "destination_already_bound"
    )
    linked = export(client, sent, output="destination")
    assert prior == export(client, sent) == export(client, sent, output="delivery")
    assert "sink-7" not in str(prior)
    assert linked["events"][0] == prior["events"][0]
    assert linked["events"][1]["inputs"] == prior["events"][1]["inputs"]
    (output,) = linked["events"][1]["outputs"]
    assert output["name"] == "sink-7"
    assert output["namespace"].endswith("/target%2Fzone/view/native")
    assert output["facets"]["version"]["datasetVersion"] == "rev/15"
    fields = output["facets"]["columnLineage"]["fields"]
    assert {k: v["inputFields"][0]["field"] for k, v in fields.items()} == {
        '["left.n"]': '["name"]',
        '["left","n"]': '["flag"]',
    }
    assert sink not in str(linked["events"])
    (target,) = [a for a in linked["correspondence"] if a["kind"] == "delivery"]
    assert target["ref"] == sent and target["observationRef"] == sink
    assert target["datasetVersion"] == "rev/15"
    assert {x["field"]: x["path"] for x in target["fields"]} == {
        '["left.n"]': ["c0"],
        '["left","n"]': ["c1"],
    }
    assert get(client, "deliveries/" + sent)["evidence"] == "L0"
    assert {x["ref"] for x in linked["correspondence"]} == {ref, sent}


def test_destination_mapping_requires_one_explicit_link_per_actual_leaf(client):
    from . import test_schema_observations as o

    _, sent, sink = setup_destination(client)
    first, second = MAPPINGS
    for pairs in (
        [first],
        [first, second, first],
        [first, second | {"path": first["path"]}],
        [first, second | {"externalPath": first["externalPath"]}],
        [first, second | {"externalPath": ["left"]}],
        [first, second | {"path": ["flag"]}],
    ):
        assert (
            bind(client, sent, sink, fields=pairs, status=422)["reason"]
            == "invalid_destination_mapping"
        )
    bind(client, sent, sink, version="   ", status=422)
    o.permit(client, g.B, purpose="observe")
    other = destination_observation(client, destination_schema(), g.B)
    bind(client, sent, other, status=404)
    export(client, sent, output="destination", status=409)
    bind(client, sent, sink)


def test_competing_destinations_commit_one_version_and_one_decision(client, db):
    _, sent, sink = setup_destination(client)

    def register(version):
        return client.post(
            "/api/v1/delivery-destinations",
            headers={"Authorization": "Bearer user"},
            json=USE
            | {
                "deliveryRef": sent,
                "observationRef": sink,
                "datasetVersion": version,
                "fieldMappings": MAPPINGS,
            },
        )

    with ThreadPoolExecutor(2) as executor:
        accepted, refused = sorted(
            executor.map(register, ["a", "b"]), key=lambda r: r.status_code
        )
    assert accepted.status_code == 201
    assert (
        refused.status_code == 409
        and refused.json()["reason"] == "destination_already_bound"
    )
    version = accepted.json()["datasetVersion"]
    graph = export(client, sent, output="destination")
    assert (
        graph["events"][1]["outputs"][0]["facets"]["version"]["datasetVersion"]
        == version
    )
    with db.transaction() as tx:
        assert tx.execute(
            """SELECT d.dataset_version FROM governance.audit a LEFT JOIN service.delivery_destination d
               ON d.decision_id=a.id WHERE a.action='bind_delivery_destination' AND a.result='allowed'"""
        ).fetchall() == [(version,)]


def test_new_external_version_never_relabels_an_earlier_delivery(client):
    ref, sent, old = setup_destination(client)
    bind(client, sent, old)
    before = export(client, sent, output="destination")
    fresh = destination_observation(
        client,
        destination_schema()
        | {
            "observedAt": "2026-08-01T00:00:00Z",
            "fields": [
                {"path": ["new.path"], "nativeType": "text"},
                {"path": ["left", "n"], "nativeType": "text"},
            ],
        },
    )
    other = query(client, known(ref, ("name",), ("flag",)))["deliveryRef"]
    export(client, other, output="destination", status=409)
    bind(client, other, fresh, status=422)
    bind(
        client,
        other,
        fresh,
        version="rev/16",
        fields=[MAPPINGS[0] | {"externalPath": ["new.path"]}, MAPPINGS[1]],
    )
    after = export(client, other, output="destination")
    (updated,) = [x for x in after["correspondence"] if x["kind"] == "delivery"]
    assert updated["observationRef"] == fresh and updated["datasetVersion"] == "rev/16"
    assert "new.path" in str(updated) and "left.n" not in str(updated)
    assert export(client, sent, output="destination") == before


def test_destination_binding_and_disclosure_are_separate_grants(client):
    _, sent, sink = setup_destination(client, actions=None)
    right = authorize(client, actions=DESTINATION_RIGHTS)["grant"]
    authorize(client, token="viewer", actions=DESTINATION_RIGHTS)
    bind(client, sent, sink, token="viewer", status=404)
    bind(client, sent, sink)
    narrowed = g.change(
        client,
        right,
        {"actions": ["trace", "export_lineage", "manage_source_metadata"]},
    )
    assert not get(client, "capabilities", operation="bind_delivery_destination")[
        "operations"
    ]
    bind(client, sent, sink, status=404)
    assert sink in str(export(client, sent, output="destination"))
    g.change(client, narrowed["grant"], {"actions": ["trace", "export_lineage"]})
    answer = export(client, sent, output="destination", status=404)
    assert sink not in str(answer) and "sink-7" not in str(answer)
    assert sink not in str(export(client, sent))


def test_destination_never_bypasses_restricted_original_disclosure(client):
    ref, sent, sink = setup_destination(client)
    bind(client, sent, sink)
    l.authorize(client)
    l.stop(client, ref, {"path": ["flag"], "position": 0})
    assert get(client, "deliveries/" + sent)["observation"] == "complete"
    denied = export(client, sent, output="destination", status=403)
    assert (
        ref not in str(denied)
        and sink not in str(denied)
        and "rev/15" not in str(denied)
    )


def test_same_external_object_in_both_roles_keeps_distinct_versions_and_paths(client):
    _, sent, schema = observed(client, destination=True)
    bind(
        client,
        sent,
        schema,
        fields=[
            {"path": ["c0"], "externalPath": ["left", "n"]},
            {"path": ["c1"], "externalPath": ["left.n"]},
        ],
    )
    graph = export(client, sent, output="destination")
    complete = graph["events"][1]
    (source,) = complete["inputs"]
    (output,) = complete["outputs"]
    assert source == {"namespace": output["namespace"], "name": "view-123"}
    assert len(graph["correspondence"]) == 2
    assert "private" not in str(graph)
    by_role = {a["kind"]: a for a in graph["correspondence"]}
    assert "datasetVersion" not in by_role["submission"]
    assert by_role["delivery"]["datasetVersion"] == "rev/15"
    assert by_role["submission"]["fields"] != by_role["delivery"]["fields"]


def test_observation_fields_never_flatten_and_private_names_are_omitted(client):
    ref, delivery, obs = observed(client)
    report = export(client, delivery)
    (basis,) = (c for c in report["correspondence"] if c["kind"] == "submission")
    assert basis["ref"] == ref and basis["observationRef"] == obs
    assert basis["name"] == "view-123" and basis["bindingRevision"] == 1
    assert {f["field"]: f["path"] for f in basis["fields"]} == {
        '["left.n"]': ["n"],
        '["left","n"]': ["id"],
    }
    assert "private" not in str(report) and "uncommitted" not in str(report)
    public = json.dumps(report["events"])
    assert ref not in public and obs not in public
    assert "view-123" in public
    item = l.trace(client, delivery, "delivery", token="user", ctx=USE)["items"][0]
    g.grant(
        client,
        "source",
        basis["source"],
        {"actions": ["rebind"]},
        token="owner",
        purpose="register",
    )
    g.post(
        client,
        f"sources/{basis['source']}/bindings",
        {"expectedRevision": 1, "contractRevision": item["contractRevision"]},
        status=201,
    )
    assert export(client, delivery) == report


def test_managed_content_uses_historical_contributions_and_loses_processor_access(
    client, db
):
    from . import test_schema_observations as o

    x, _, s, t, adopted, permit, _ = m.setup(client, db)
    authorize(client, token="viewer", actions=DESTINATION_RIGHTS)
    delivery = query(client, m.request(client, x), token="viewer")["deliveryRef"]
    report = export(client, delivery, token="viewer")
    assert {c["ref"] for c in report["correspondence"]} == {
        delivery,
        adopted["content"],
    }
    assert report["coverage"] == "partial"
    assert "gate" not in str(report) and s not in str(report) and t not in str(report)
    o.permit(client, purpose="observe")
    sink = destination_observation(client, destination_schema())
    bind(
        client, delivery, sink, token="viewer", fields=[MAPPINGS[0] | {"path": ["out"]}]
    )
    explicit = export(client, delivery, token="viewer", output="destination")
    assert explicit["coverage"] == "partial" and "gate" not in str(explicit)
    assert {item["ref"] for item in explicit["correspondence"]} == {
        delivery,
        adopted["content"],
    }
    g.change(client, permit, None)
    get(client, "deliveries/" + delivery, token="viewer")
    export(client, delivery, token="viewer", status=403)
    export(client, delivery, token="viewer", output="destination", status=403)


def test_no_inferred_external_identity_without_metadata(client):
    ref, delivery, obs = observed(client, manage=False)
    report = export(client, delivery)
    assert (
        obs not in str(report)
        and "view-123" not in str(report)
        and "left" not in str(report)
    )
    assert {e["ref"] for e in report["correspondence"]} == {ref, delivery}


def test_field_mapping_also_requires_model_visibility(client):
    _, delivery, obs = observed(client, model_access=False)
    report = export(client, delivery)
    assert (
        obs not in str(report)
        and "view-123" not in str(report)
        and "left" not in str(report)
    )


def test_ambiguous_mapping_stays_internal(client):
    _, delivery, _ = observed(client, ambiguous=True)
    report = export(client, delivery)
    fields = report["events"][1]["outputs"][0]["facets"]["columnLineage"]["fields"]
    assert fields['["c0"]']["inputFields"][0]["field"] == '["left","n"]'
    assert fields['["c1"]']["inputFields"][0]["field"] == '["n"]'
    assert "left.n" not in str(report)


def test_no_single_observation_implied_between_two_versions_of_same_object(client):
    _, delivery, _ = observed(client, ambiguous="same")
    response = export(client, delivery)
    assert "view-123" not in str(response) and "observationRef" not in str(response)


def test_no_export_for_unconfirmed_handoff(client, monkeypatch):
    from suliu import queries

    monkeypatch.setattr(queries, "observe", lambda *args, **kwargs: None)
    _, delivery = setup(client)
    assert export(client, delivery, status=409)["reason"] == "delivery_unconfirmed"


def test_blocked_condition_on_filtered_out_member_stops_export(client):
    ref, delivery = setup(client)
    l.authorize(client)
    l.stop(client, ref, {"path": ["flag"], "position": 0})
    assert get(client, "deliveries/" + delivery)["observation"] == "complete"
    denied = export(client, delivery, status=403)
    assert ref not in str(denied) and "flag" not in str(denied)


def test_historical_receipt_does_not_reauthorize_old_fields(client):
    ref = str(g.load_batch(client))
    authorize(client)
    grant = g.grant(client, "submission", ref, RIGHTS)
    delivery = query(client, known(ref, ("name",), ("flag",)))["deliveryRef"]
    g.change(client, grant["grant"], RIGHTS | {"disclose": [["name"]]})
    get(client, "deliveries/" + delivery)
    export(client, delivery, status=403)


def test_no_blanket_export_authority(client):
    ref = str(g.load_batch(client))
    g.grant(client, "submission", ref, RIGHTS)
    delivery = query(client, known(ref, ("name",)))["deliveryRef"]
    authorize(client, actions=["trace"])
    export(client, delivery, status=404)
    assert not get(client, "capabilities", operation="export_lineage")["operations"]
    authorize(client, token="viewer", actions=["export_lineage"])
    assert not get(client, "capabilities", operation="export_lineage", token="viewer")[
        "operations"
    ]
    export(client, delivery, token="viewer", status=404)
    authorize(client, token="owner")
    export(client, delivery, token="owner", status=404)
    export(client, delivery, ctx=USE | {"domain": "B"}, status=403)


def test_internal_predicates_and_disclosure_only_restriction_do_not_escape(client, db):
    from uuid import UUID

    from .test_service import permissions

    ref = str(g.load_batch(client))
    authorize(client)
    g.grant(
        client,
        "submission",
        ref,
        permissions() | {"disclose": FIELDS, "project": FIELDS},
    )
    delivery = query(client, known(ref, ("name",)) | {"filter": l.FILTER})[
        "deliveryRef"
    ]
    report = export(client, delivery)
    assert report["coverage"] == "partial"
    assert "internal" not in str(report) and "keep" not in str(report)
    assert "flag" in str(report) and "yes" not in str(report)
    with db.transaction() as tx:
        g.record_restriction(
            tx,
            g.ctx(),
            UUID(ref),
            basis="metadata exit",
            action="disclose",
            path=("flag",),
        )
    reduced = export(client, delivery)
    assert "flag" not in str(reduced)
    assert (
        reduced["events"][1]["outputs"][0]["facets"]["columnLineage"]["dataset"] == []
    )


def test_expression_depends_only_on_actual_operands(client):
    from .test_evaluation import ROWS, SCHEMA
    from .test_sources import submit

    binding = g.setup_source(client, descriptor=SCHEMA)
    ref = submit(client, binding, ROWS, count=len(ROWS))["submission"]
    authorize(client)
    all_fields = [["a"], ["b"], ["n"]]
    g.grant(
        client,
        "submission",
        ref,
        {
            "describe": all_fields,
            "read": all_fields,
            "expression": all_fields,
            "disclose": all_fields,
            "actions": ["verify_delivery"],
            "recipient": "user",
        },
    )
    delivery = query(
        client,
        known(ref, ("a",))
        | {"projection": [{"key": "a.b", "path": ["a"], "add": ["b"]}]},
    )["deliveryRef"]
    report = export(client, delivery)
    output = report["events"][1]["outputs"][0]
    fields = output["facets"]["columnLineage"]["fields"]
    sources = fields['["a.b"]']["inputFields"]
    assert {entry["field"] for entry in sources} == {'["a"]', '["b"]'}
    assert all(
        origin["transformations"] == [{"type": "DIRECT", "subtype": "TRANSFORMATION"}]
        for origin in sources
    )


def test_partial_file_does_not_become_a_complete_run(api):
    from . import test_schema_observations as o

    source = g.setup_source(api, descriptor=m.a.MODEL)["source"]
    authorize(api, actions=DESTINATION_RIGHTS)
    o.permit(api, purpose="observe")
    sink = destination_observation(api, destination_schema())
    g.grant(
        api, "source", source, {"actions": ["submit", "submit_file"]}, purpose="send"
    )
    ref = f.send(api, source, *f.encode([[{"v": "first"}, {"v": "last"}]]))[
        "submission"
    ]
    g.grant(api, "submission", ref, f.READ)
    body = known(ref, ("v",))
    delivery = f.request(api, body)["deliveryRef"]
    assert export(api, delivery, status=409)["reason"] == "delivery_unconfirmed"
    assert (
        bind(api, delivery, sink, fields=MAPPINGS[:1], status=409)["reason"]
        == "delivery_unconfirmed"
    )
    f.request(api, body, resume=f.resume(delivery, 1, 0))
    report = export(api, delivery)
    assert report["events"][1]["eventType"] == "COMPLETE"
    assert "first" not in str(report) and "last" not in str(report)
    bind(api, delivery, sink, fields=MAPPINGS[:1])
    linked = export(api, delivery, output="destination")
    assert linked["events"][1]["outputs"][0]["name"] == "sink-7"
    assert linked["events"][0] == report["events"][0]


def test_confirmed_delivery_lineage(client):
    ref, delivery = setup(client)
    (operation,) = get(client, "capabilities", operation="export_lineage")["operations"]
    assert operation["bindings"][0]["operationId"] == "exportLineage"
    reply = export(client, delivery)
    assert reply == export(client, delivery)
    assert reply["deliveryRef"] == delivery
    start, end = reply["events"]
    assert [start["eventType"], end["eventType"]] == ["START", "COMPLETE"]
    assert start["run"] == end["run"] == {"runId": delivery}
    assert start["eventTime"] <= end["eventTime"]
    assert {c["ref"] for c in reply["correspondence"]} == {ref, delivery}
    assert "yes" not in str(reply) and "internal" not in str(reply)
    assert "second" not in str(reply)
    facet = end["outputs"][0]["facets"]["columnLineage"]
    origins = facet["fields"]['["c0"]']["inputFields"]
    assert [v["field"] for v in origins] == ['["name"]']
    assert all(t["type"] == "DIRECT" for o in origins for t in o["transformations"])
    assert {v["field"] for v in facet["dataset"]} == {'["name"]', '["flag"]'}
    assert all(
        t["type"] == "INDIRECT" for o in facet["dataset"] for t in o["transformations"]
    )
