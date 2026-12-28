"""在当前可见的元数据中搜索。目录条目沿用原对象的身份，不读取数据正文。"""

from collections import defaultdict
from dataclasses import dataclass, replace
from uuid import UUID

from . import ingestion, storage, supply
from .governance.policy import Target, Use
from .governance.records import (
    Denied,
    GrantError,
    catalog_decisions,
    catalog_grants,
    discovery_actions,
    visible_revisions,
)
from .model.registry import catalog_mappings, catalog_models
from .service import releases
from .service.catalog import Entry, Relation
from .service.description import published


@dataclass(frozen=True)
class Scope:
    kind: str
    ref: UUID
    revision: UUID
    anchors: tuple
    parents: tuple
    scope_key: str | None = None
    dataset: UUID | None = None
    binding: int | None = None
    positions: tuple[int, ...] | range | None = None


def _ranges(tx, domain, grants):
    refs = defaultdict(list)
    for kind, ref in grants:
        refs[kind].append(ref)
    if submissions := refs["source_slice"]:
        origins = ingestion.submission_origins(tx, domain, submissions)
        items = ingestion.get_submissions(tx, domain, set(submissions))
        for ref, (parents, binding) in origins.items():
            if items[ref].records:
                batch = items[ref].batch
                positions = (
                    batch.valid
                    if batch.unknown or batch.conflicts
                    else range(batch.received)
                )
                yield Scope(
                    "source_slice",
                    ref,
                    parents[2],
                    (ref,),
                    parents,
                    binding=binding,
                    positions=positions,
                )
    if not (refs["dataset"] or refs["content"]):
        return
    datasets = defaultdict(list)
    for (
        kind,
        ref,
        dataset,
        parts,
        default,
        key,
        selection,
        content,
        rev,
    ) in storage.catalog_ranges(tx, domain, refs["dataset"], refs["content"]):
        if kind == "content":
            yield Scope(kind, ref, rev, (ref,), (dataset,), dataset=dataset)
        else:
            datasets[ref].append((parts, default, key, selection, content, rev))
    for ref, rows in datasets.items():
        parts, default = rows[0][:2]
        if not rows[0][3]:
            yield Scope("dataset", ref, default, (), (ref,))
            continue
        models = {row[5] for row in rows}
        if len(models) == 1 and len(rows) == (len(parts) or 1):
            yield Scope(
                "dataset",
                ref,
                models.pop(),
                tuple(r[3] for r in rows),
                (ref, *(r[4] for r in rows)),
            )
        if parts:
            for _, _, key, selection, content, revision in rows:
                yield Scope("dataset", ref, revision, (selection,), (ref, content), key)


def _relations(tx, ctx, models):
    domain = ingestion.domain_of(ctx)
    mappings = list(catalog_mappings(tx, domain, models, ctx.purpose))
    revisions = defaultdict(set)
    revisions[ctx.domain].update(models)
    for ref, body in mappings:
        revisions[ctx.domain].add(ref)
        for end in (body.source, body.target):
            revisions[end.domain].add(end.revision)
    visible = {
        key: visible_revisions(tx, replace(ctx, domain=key), refs)
        for key, refs in revisions.items()
    }
    links = defaultdict(lambda: defaultdict(list))
    for ref, body in mappings:
        if ref not in visible[ctx.domain] or not all(
            e.revision in visible[e.domain] for e in (body.source, body.target)
        ):
            continue
        for side in ("source", "target"):
            end = getattr(body, side)
            if end.domain == ctx.domain and end.revision in models:
                for pair in body.fields:
                    links[end.revision][getattr(pair, side)].append(
                        Relation(
                            revision=ref,
                            role=end.role,
                            side=side,
                            direction=body.direction,
                            relation=pair.relation,
                            scopeKey=body.scope_key,
                        )
                    )
    return visible[ctx.domain], links


def _direct(tx, ctx, params, target):
    grants = catalog_grants(tx, ctx, params.kind, target)
    domain = ingestion.domain_of(ctx)
    scopes = [
        entry
        for entry in _ranges(tx, domain, grants)
        if not target
        or (params.scopeKey, params.dataset) == (entry.scope_key, entry.dataset)
    ]
    models = catalog_models(tx, domain, {s.revision for s in scopes})
    candidates = []
    for s in scopes:
        definition = models[s.revision][0]
        kind = "submission" if s.kind == "source_slice" else s.kind
        use = Use(
            "discover",
            Target(kind=kind, ref=s.ref),
            binding_revision=s.binding,
            input_positions=s.positions,
        )
        candidates.append(
            (use, grants[s.kind, s.ref], (*s.parents, definition, s.revision))
        )
    decisions = list(catalog_decisions(tx, ctx, candidates))
    descriptions = {
        s.revision
        for s, d in zip(scopes, decisions, strict=True)
        if d and d.permissions.describe and (target or "list" in d.permissions.actions)
    }
    if params.mapping or target:
        visible, relations = _relations(tx, ctx, descriptions)
    else:
        visible = visible_revisions(tx, ctx, descriptions)
        relations = {}
    projections = {}
    for s, grant in zip(scopes, decisions, strict=True):
        if not grant or not target and "list" not in grant.permissions.actions:
            continue
        if target and not grant.permissions.describe:
            raise Denied(
                Use(
                    "describe",
                    Target(
                        kind="submission" if s.kind == "source_slice" else s.kind,
                        ref=s.ref,
                    ),
                ),
                "operation_not_granted",
                visible=True,
            )
        if target and params.revision and params.revision != s.revision:
            raise GrantError("revision_conflict")
        _, label, model = models[s.revision]
        paths = grant.permissions.describe
        key = (s.revision, paths)
        if key not in projections:
            projections[key] = published(model, paths) if paths else None
        desc = projections[key]
        yield Entry(
            kind=s.kind,
            ref=s.ref,
            anchors=(grant.grant_id, *s.anchors),
            descriptor=desc,
            revision=s.revision,
            scope_key=s.scope_key,
            dataset=s.dataset,
            label=label if desc and s.revision in visible else None,
            relations=relations.get(s.revision, {}),
        )


def _supply(tx, ctx, params, target):
    if target:
        targets = [{"kind": params.kind, "ref": target}]
    else:
        _, candidates = discovery_actions(tx, ctx)
        targets = releases.active_targets(tx, ctx, candidates or [])
    for obj in targets:
        if params.kind and obj["kind"] != params.kind:
            continue
        source = supply.SupplyTarget.model_validate(obj)
        try:
            ports, _ = supply.describe_in(tx, ctx, source)
        except (Denied, storage.ReadError):
            if target:
                raise
            continue
        for part in ports:
            item = part["input"]
            if target:
                if params.selection and params.selection != item.selection:
                    raise GrantError("selection_conflict")
                if params.port and params.port != item.port:
                    continue
                if params.role and params.role != item.role:
                    continue
                if params.ordinal is not None and params.ordinal != item.ordinal:
                    continue
            yield Entry(
                kind=source.kind,
                ref=source.ref,
                descriptor=part["descriptor"],
                anchors=(item.selection,),
                slot=item.model_dump(exclude={"target"}),
                label=item.port,
            )


def entries(tx, ctx, params, target=None):
    if params.supply is not True and params.kind not in ("asset", "product"):
        yield from _direct(tx, ctx, params, target)
    if params.supply is not False and params.kind not in ("source_slice", "content"):
        yield from _supply(tx, ctx, params, target)
