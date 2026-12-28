"""从已确认交接导出 OpenLineage。读取交付依据与权限，不读取正文或执行原查询。"""

import json
from collections import defaultdict
from dataclasses import replace
from urllib.parse import quote
from uuid import UUID

from . import ingestion, lineage, managed, queries
from .governance.impact import Selection, Start
from .governance.policy import Target, Use
from .governance.records import (
    Denied,
    GrantError,
    audit,
    authorized_transaction,
    decide_use,
    require,
    visible_revisions,
)
from .service import delivery

PRODUCER = "https://github.com/Lunriv/suliu"
RUN_SCHEMA = "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent"
COLUMN_SCHEMA = "https://openlineage.io/spec/facets/1-2-0/ColumnLineageDatasetFacet.json#/$defs/ColumnLineageDatasetFacet"
VERSION_SCHEMA = "https://openlineage.io/spec/facets/1-0-0/DatasetVersionDatasetFacet.json#/$defs/DatasetVersionDatasetFacet"


def _path(path):
    return json.dumps(path, ensure_ascii=False, separators=(",", ":"))


def _object(namespace, kind, key, native):
    return namespace, kind, "native" if native else "key", native or key


def _external(tx, ctx, record):
    """观察可对应字段，但不能单独证明某个字段参与过交付。"""
    if not visible_revisions(tx, ctx, {record["modelRevision"]}):
        return {}
    rows = tx.execute(
        """SELECT o.id,o.namespace,o.kind,o.object_key,o.native_id,b.field_mappings
           FROM ingestion.binding_observation b JOIN ingestion.schema_observation o ON o.id=b.observation_id
           WHERE b.source_id=%s AND b.binding_revision=%s""",
        (record["source"], record["binding"]),
    ).fetchall()
    choices = defaultdict(list)
    observations = defaultdict(set)
    for ref, namespace, kind, key, native, mappings in rows:
        identity = _object(namespace, kind, key, native)
        for mapping in mappings:
            observations[identity].add(ref)
            choices[tuple(mapping["target"])].append(
                (ref, identity, tuple(mapping["path"]))
            )
    # 同一外部对象在绑定中出现多份映射版本时，不能任选一份作为整组字段的依据。
    return {
        path: options[0]
        for path, options in choices.items()
        if len(options) == 1 and len(observations[options[0][1]]) == 1
    }


def _review(tx, ctx, detail, record):
    """依原版、原选择核准实际使用范围。新许可不能反证原条件、位置和披露仍相同。"""
    target = detail["target"]
    direct = target.kind == "source_slice"
    terms = defaultdict(set)
    for dep in record["dependencies"]:
        for reason in dep["reasons"]:
            terms[reason["operation"]].add(tuple(dep["path"]))
    if direct:
        parents, binding = ingestion.submission_origins(
            tx, ingestion.domain_of(ctx), [target.ref]
        )[target.ref]
        positions = tuple(record["inputScope"]["positions"])
        selection = None
    else:
        if target.kind == "dataset":
            anchors = tuple(
                dict.fromkeys(
                    UUID(
                        entry.get("timeBasis", {}).get("selection", entry["selection"])
                    )
                    for entry in detail["contents"]
                )
            )
            target = target.model_copy(update={"selections": anchors})
        selection = managed.identify(tx, ctx, target, replay=True)
        if [str(group.content) for group in selection.groups] != [
            entry["content"] for entry in detail["contents"]
        ]:
            raise GrantError("lineage_not_proven")
        parents, binding, positions = selection.parents, None, None
    use = Use(
        "disclose",
        Target(kind="submission" if direct else target.kind, ref=target.ref),
        fields=tuple(terms["projection"]),
        expressions=tuple(terms["expression"]),
        qualifiers=tuple(terms["filter"]),
        recipient=ctx.identity.response_recipient,
        binding_revision=binding,
        input_positions=positions,
        positions=positions or (),
        content_positions=managed._content_positions(selection.groups)
        if selection
        else None,
    )
    decision = decide_use(tx, ctx, use, ancestors=parents)
    if decision.grant_id != record["grant"]:
        raise Denied(use, "approval_changed")
    p = decision.permissions
    if not (terms["projection"] | terms["expression"]) <= p.describe:
        raise Denied(use, "field_restricted")
    if selection:
        index = record["predicateIndex"]
        if index is not None:
            use = replace(use, predicate=p.filters[index])
        proof, *_ = managed.processing(tx, ctx, selection, decision, use)
        proven = {str(ref): str(grant.grant_id) for ref, grant in proof.grants.items()}
        if proof.computed or any(
            proven.get(part["submission"]) != part["grant"]
            for part in record["contributions"]
        ):
            raise Denied(use, "approval_changed")
    visible = p.describe & p.disclose
    controls = (terms["filter"] & visible) - terms["projection"] - terms["expression"]
    if controls:
        # 条件影响成员资格。本次还要公开条件列的名字，因此须单独核对其披露范围。
        probe = replace(
            use,
            fields=tuple(controls & p.project),
            expressions=tuple(controls - p.project),
        )
        try:
            decide_use(tx, ctx, probe, ancestors=parents)
        except Denied:
            visible -= controls
    return visible


def _identity(namespace, kind, ref):
    return {"namespace": namespace, "name": f"{kind}/{ref}"}


def _dependencies(record, visible):
    direct = defaultdict(set)
    indirect = defaultdict(set)
    complete = True
    plan = record["query"]
    projections = {output["key"]: output for output in plan["outputs"]}

    if record.get("dataset"):
        parts = [
            ("content", p["content"], p["dependencies"])
            for p in record["contributions"]
            if not p.get("membership")
        ]
    else:
        parts = [("submission", record["submission"], record["dependencies"])]
    for kind, reference, deps in parts:
        for dependency in deps:
            path = tuple(dependency["path"])
            reasons = [
                reason
                for reason in dependency["reasons"]
                if reason["operation"] != "internal_filter"
            ]
            if len(reasons) != len(dependency["reasons"]):
                complete = False
            if path not in visible or not reasons:
                complete = False
                continue
            src = (kind, reference, path)
            for reason in reasons:
                op = reason["operation"]
                if op in ("projection", "expression"):
                    key = reason["output"]
                    suffix = (
                        path[len(projections[key]["path"]) :]
                        if op == "projection"
                        else ()
                    )
                    name = (key, *suffix)
                    direct[name].add(
                        (src, "IDENTITY" if op == "projection" else "TRANSFORMATION")
                    )
                elif op in ("distinct", "filter"):
                    indirect[src].add("GROUP_BY" if op == "distinct" else "FILTER")
                else:
                    raise GrantError("lineage_not_proven")
    if not direct or {path[0] for path in direct} != set(projections):
        raise GrantError("lineage_not_proven")
    return direct, indirect, complete


def _delivery(tx, ctx, ref):
    require(tx, ctx, Use("trace", Target(kind="domain")))
    detail = queries.verify_in(tx, ctx, ref)
    if detail["observation"] != "complete" or detail["missing"]:
        raise GrantError("delivery_unconfirmed")
    if "release" in detail or "processing" in detail:
        raise GrantError("lineage_not_proven")
    selection = Selection(target=Start(kind="delivery", ref=ref))
    record = lineage._history(tx, ctx, selection, "member", 1, None)["items"][0]
    if not record["sendingAt"] or record["observation"] != "complete":
        raise GrantError("delivery_unconfirmed")
    if record.get("processingInputs"):
        raise GrantError("lineage_not_proven")
    visible = _review(tx, ctx, detail, record)
    return record, _dependencies(record, visible)


def bind_destination(db, ctx, body, confirm):
    with authorized_transaction(db, ctx) as tx:
        use = Use("bind_delivery_destination", Target(kind="domain"))
        authority = decide_use(tx, ctx, use)
        require(tx, ctx, Use("manage_source_metadata", Target(kind="domain")))
        ref, obs = body.deliveryRef, body.observationRef
        _, (outputs, _, _) = _delivery(tx, ctx, ref)
        _, observed = ingestion.get_observations(tx, ingestion.domain_of(ctx), [obs])[
            obs
        ]
        fields = {item.path: item.external_path for item in body.fieldMappings}
        names = set(fields.values())
        if (
            len(fields) != len(body.fieldMappings)
            or fields.keys() != outputs.keys()
            or len(names) != len(fields)
            or not names <= {f.path for f in observed.fields}
        ):
            raise GrantError("invalid_destination_mapping")
        decision = audit(
            tx,
            ctx,
            use,
            "allowed",
            authority.grant_id,
            deliveryRef=str(ref),
            observationRef=str(obs),
        )
        if not delivery.bind_destination(
            tx,
            ref,
            obs,
            body.datasetVersion,
            [
                item.model_dump(mode="json", by_alias=True)
                for item in body.fieldMappings
            ],
            decision,
        ):
            raise GrantError("destination_already_bound")
        return confirm(
            {
                "deliveryRef": ref,
                "observationRef": obs,
                "datasetVersion": body.datasetVersion,
            }
        )


def _destination(tx, ref):
    row = tx.execute(
        """SELECT o.id,o.namespace,o.kind,o.object_key,o.native_id,d.dataset_version,d.field_mappings
           FROM service.delivery_destination d
           JOIN ingestion.schema_observation o ON o.id=d.observation_id
           WHERE d.delivery_id=%s""",
        (ref,),
    ).fetchone()
    if not row:
        raise GrantError("destination_not_bound")
    obs, scope, kind, key, native, version, pairs = row
    return (
        obs,
        _object(scope, kind, key, native),
        version,
        {tuple(pair["path"]): tuple(pair["externalPath"]) for pair in pairs},
    )


def _external_name(namespace, identity):
    scope, kind, identifier, name = identity
    suffix = "/".join(quote(v, safe="") for v in (scope, kind, identifier))
    return {"namespace": namespace + "/external/" + suffix, "name": name}


def _graph(ctx, record, deps, links, destination):
    direct, indirect, complete = deps
    namespace = "suliu://" + "/".join(
        quote(v, safe="") for v in (ctx.identity.organization, ctx.domain)
    )
    ref = record["deliveryRef"]
    fields = {}
    target = _identity(namespace, "delivery", ref)
    external = {}
    basis = {}
    if destination:
        observation, identity, version, external = destination
        target = _external_name(namespace, identity)
        basis = {"observationRef": observation, "datasetVersion": version}
    assets = {}

    def asset(identity, kind, reference, path, external_path, **basis):
        key = (identity["namespace"], identity["name"], kind)
        entry = assets.setdefault(
            key, identity | {"kind": kind, "ref": reference, "fields": {}, **basis}
        )
        field = _path(external_path)
        entry["fields"][field] = path
        return key[0], key[1], field

    def origin(kind, reference, path):
        if path in links:
            observation, identity, external_path = links[path]
            return asset(
                _external_name(namespace, identity),
                kind,
                reference,
                path,
                external_path,
                observationRef=observation,
                source=record["source"],
                bindingRevision=record["binding"],
            )
        return asset(_identity(namespace, kind, reference), kind, reference, path, path)

    def dependency(src, kind, subtypes):
        ns, name, field = origin(*src)
        return {
            "namespace": ns,
            "name": name,
            "field": field,
            "transformations": [
                {"type": kind, "subtype": subtype} for subtype in sorted(subtypes)
            ],
        }

    for path, origins in sorted(direct.items()):
        _, _, field = asset(
            target,
            "delivery",
            ref,
            path,
            external[path] if destination else path,
            **basis,
        )
        fields[field] = {
            "inputFields": [
                dependency(src, "DIRECT", [subtype]) for src, subtype in sorted(origins)
            ]
        }
    facet = {
        "_producer": PRODUCER,
        "_schemaURL": COLUMN_SCHEMA,
        "fields": fields,
        "dataset": [
            dependency(src, "INDIRECT", ops) for src, ops in sorted(indirect.items())
        ],
    }
    facets = {"columnLineage": facet}
    if destination:
        facets["version"] = {
            "_producer": PRODUCER,
            "_schemaURL": VERSION_SCHEMA,
            "datasetVersion": version,
        }
    inputs = [
        {"namespace": ns, "name": name}
        for ns, name, kind in sorted(assets)
        if kind != "delivery"
    ]
    shared = {
        "schemaURL": RUN_SCHEMA,
        "producer": PRODUCER,
        "run": {"runId": ref},
        "job": {"namespace": namespace, "name": "delivery"},
    }
    events = [
        shared
        | {
            "eventTime": record["sendingAt"],
            "eventType": "START",
            "inputs": inputs,
            "outputs": [],
        },
        shared
        | {
            "eventTime": record["confirmedAt"],
            "eventType": "COMPLETE",
            "inputs": inputs,
            "outputs": [target | {"facets": facets}],
        },
    ]
    mapping = [
        entry
        | {
            "fields": [
                {"field": k, "path": v} for k, v in sorted(entry["fields"].items())
            ]
        }
        for _, entry in sorted(assets.items())
    ]
    return {
        "deliveryRef": ref,
        "coverage": "complete" if complete else "partial",
        "events": events,
        "correspondence": mapping,
    }


def export(db, ctx, ref, confirm, *, output="delivery"):
    with authorized_transaction(db, ctx) as tx:
        use = Use("export_lineage", Target(kind="domain"))
        authority = decide_use(tx, ctx, use)
        record, deps = _delivery(tx, ctx, ref)
        destination = None
        links = {}
        if output == "destination" or record["submission"]:
            try:
                decide_use(
                    tx, ctx, Use("manage_source_metadata", Target(kind="domain"))
                )
            except Denied:
                if output == "destination":
                    raise
            else:
                if output == "destination":
                    destination = _destination(tx, ref)
                if record["submission"]:
                    links = _external(tx, ctx, record)
        result = confirm(_graph(ctx, record, deps, links, destination))
        audit(
            tx,
            ctx,
            use,
            "allowed",
            authority.grant_id,
            deliveryRef=str(ref),
            coverage=result.coverage,
            output=output,
        )
        return result
