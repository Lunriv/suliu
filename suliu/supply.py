"""U03 / U06 只解析本次请求的公开端口。来源处理与交接复用受管路径。"""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, StrictInt

from . import ingestion, managed, storage
from .access import Disclosure, approve_result, bind_resume
from .computation.plan import Input, Output, Plan, infer_output, operations
from .governance.policy import Decision, Target, Use
from .governance.records import (
    Denied,
    authorized_transaction,
    decide_use,
    port_access,
    recheck,
)
from .handoffs import reserve_managed
from .model.descriptor import DataDescriptor, Name, Path, Spec, leaf_paths
from .model.mapping import covers_projection, projection_paths
from .model.registry import get_revision, mapping_endpoints, resolve_model, retirements
from .service import delivery, products, releases
from .service.description import published
from .sources import Sources


class SupplyTarget(Spec):
    kind: Literal["dataset", "asset", "product"]
    ref: UUID


class Slot(Spec):
    role: Name
    ordinal: StrictInt = Field(ge=0, le=2**63 - 1)


class SupplyInput(Slot):
    target: SupplyTarget
    selection: UUID
    port: Name


class Projection(Slot):
    key: Name
    path: Path


def validate_slots(inputs, projection):
    slots = {(i.role, i.ordinal) for i in inputs}
    if (
        len(slots) != len(inputs)
        or slots != {(o.role, o.ordinal) for o in projection}
        or len({o.key for o in projection}) != len(projection)
        or len({(i.target, i.selection) for i in inputs}) != 1
    ):
        raise ValueError(
            "one fixed supply, distinct bound slots and output keys required"
        )


@dataclass(frozen=True)
class MappingCheck:
    use: Use
    decision: Decision
    until: datetime | None

    def review(self, tx, ctx):
        ref = self.use.target.ref
        # 与映射解除在同一修订上排序，再读当前禁令。
        tx.execute("SELECT id FROM model.revision WHERE id=%s FOR SHARE", (ref,))
        recheck(tx, ctx, self.use, self.decision, ())
        if (
            self.until
            and self.until <= tx.execute("SELECT statement_timestamp()").fetchone()[0]
        ) or any(r.effective and r.action == "retire" for r in retirements(tx, ref)):
            raise Denied(self.use, "mapping_unavailable")


@dataclass(frozen=True)
class Check:
    selection: UUID
    disclosures: tuple[Disclosure, ...]
    mappings: tuple[MappingCheck, ...]
    pins: tuple[releases.ReleaseItem, ...]

    def review(self, tx, ctx, *, prepared=False):
        for mapping in self.mappings:
            mapping.review(tx, ctx)
        if not releases.can_send(tx, self.selection, prepared):
            raise Denied(self.disclosures[0].use, "supply_changed")
        for item in self.pins:
            try:
                storage.verify_pin(
                    tx, item.content, item.representation, item.retain_until
                )
            except storage.ReadError:
                raise Denied(
                    self.disclosures[0].use, "representation_unavailable"
                ) from None


@dataclass(frozen=True)
class Route:
    item: releases.ReleaseItem
    revision: UUID
    descriptor: DataDescriptor
    paths: dict[Path, Path]
    content: managed.Content
    fixed: managed.Selection
    mapping: MappingCheck | None


def _route(tx, ctx, document, item, terms, contract, mapping, now):
    domain = ingestion.domain_of(ctx)
    revision = contract.model_revision if contract else item.model_revision
    fields = terms.get((item.port, revision), frozenset())
    if contract:
        fields = fields.intersection(contract.fields)
    if not fields:
        raise storage.ReadError("not_found")
    if item.representation:
        storage.verify_pin(tx, item.content, item.representation, item.retain_until)
    content = managed.Content(kind="content", ref=item.content, dataset=item.dataset)
    if not mapping:
        fixed = managed.identify(tx, ctx, content)
        reader = (
            fixed.model
            if fixed.model.revision == revision
            else resolve_model(tx, domain, revision=revision)
        )
        return Route(
            item,
            revision,
            reader.descriptor,
            {p: p for p in fields},
            content,
            fixed,
            None,
        )
    use = Use("use_mapping", Target(kind="revision", ref=mapping), combine=True)
    decision = decide_use(tx, ctx, use)
    body = get_revision(tx, domain, mapping).draft.body
    if not covers_projection(
        body,
        ctx.purpose,
        now,
        key=document.supply.key,
        until=document.supply.valid_until,
    ) or any(r.effective and r.action == "retire" for r in retirements(tx, mapping)):
        raise Denied(use, "mapping_unavailable")
    endpoints = mapping_endpoints(tx, domain, body)
    route = projection_paths(body, endpoints, ctx.domain, contract)
    if not route or route[0].revision != item.model_revision:
        raise Denied(use, "mapping_unavailable")
    writer, paths = route
    reader = next(m for m in endpoints if m.revision == revision)
    fixed = managed.identify(tx, replace(ctx, domain=writer.domain.key), content)
    return Route(
        item,
        revision,
        reader.descriptor,
        {p: paths[p] for p in fields},
        content,
        fixed,
        MappingCheck(use, decision, body.valid_until),
    )


def _resolve(tx, ctx, target, inputs=None):
    use = Use(
        "query_supply",
        Target(kind=target.kind, ref=target.ref),
        recipient=ctx.identity.response_recipient,
    )
    authority = decide_use(tx, ctx, use)
    selection, _, ref, key = releases.head(tx, target, ctx.purpose, use.recipient)
    if not selection:
        raise storage.ReadError("not_found")
    if inputs and selection != inputs[0].selection:
        raise storage.ReadError("selection_conflict")
    domain = ingestion.domain_of(ctx)
    doc = releases.manifest(tx, domain, ref, ctx.purpose)
    terms = {
        (p.port, p.revision): p.fields
        for p in authority.permissions.supply
        if p.scope_key == key
    }
    contracts = {}
    mappings = {}
    if target.kind == "product":
        version = products.service_version(tx, target.ref, doc.target.version)
        contracts = {
            p.port: p
            for p in get_revision(
                tx, domain, version.contract_revision
            ).draft.body.ports
        }
        mappings = {b.port: b.mapping for b in version.bindings}
    requested = {i.port for i in inputs} if inputs else {p for p, _ in terms}
    now = (
        tx.execute("SELECT statement_timestamp()").fetchone()[0]
        if any(mappings.values())
        else None
    )
    routes = {}
    for item in doc.items:
        if item.port not in requested:
            continue
        try:
            routes[item.port] = _route(
                tx,
                ctx,
                doc,
                item,
                terms,
                contracts.get(item.port),
                mappings.get(item.port),
                now,
            )
        except (Denied, storage.ReadError):
            if inputs:
                raise
    if inputs and routes.keys() != requested:
        raise Denied(use, "unknown_port")
    return use, authority, selection, routes


def _open(tx, ctx, use, authority, route, paths=None):
    access = replace(use, action="project" if paths else "discover", fields=paths or ())
    decision = port_access(
        tx,
        ctx,
        authority,
        access,
        route.fixed.parents,
        frozenset(paths or route.paths.values()),
        route.fixed.model.domain.key,
    )
    return access, decision


def describe(db, ctx, target):
    with authorized_transaction(db, ctx) as tx:
        use, authority, selection, routes = _resolve(tx, ctx, target)
        ports = []
        actions = authority.permissions.actions
        for route in routes.values():
            item = route.item
            try:
                access, decision = _open(tx, ctx, use, authority, route)
                _, model, visible = managed.describe_fixed(
                    tx,
                    ctx,
                    route.content,
                    db.settings.max_members,
                    route.fixed,
                    decision,
                    access,
                    publication=route.item.requirement,
                )
            except (Denied, storage.ReadError):
                continue
            paths = {
                p
                for p, origin in route.paths.items()
                if origin in visible.permissions.project
            }
            # 只有整条路径都获准时才能投影父对象，映射端不合成嵌套对象。
            physical = operations(model.descriptor, visible.permissions.project, set())[
                "project"
            ]
            offered = {
                key: source
                for key, source in _paths(route, paths).items()
                if source in physical
            }
            if offered:
                actions -= {"verify_delivery", "export"} - visible.permissions.actions
                ports.append(
                    {
                        "input": SupplyInput(
                            target=target,
                            selection=selection,
                            port=item.port,
                            role=item.role,
                            ordinal=item.ordinal,
                        ),
                        "descriptor": published(route.descriptor, paths),
                        "project": list(offered),
                    }
                )
        if not ports:
            raise Denied(use, "supply_unavailable")
        return ports, actions


def _paths(route, paths):
    return {
        p: route.paths[p] if route.mapping else p
        for p in operations(route.descriptor, paths, set())["project"]
        if not route.mapping or p in route.paths
    }


def deliver(db, ctx, inputs, projection, render, file=None, *, journal=None):
    target = inputs[0].target
    with authorized_transaction(db, ctx) as tx:
        use, authority, selection, routes = _resolve(tx, ctx, target, inputs)
        if file and file.original:
            ctx = bind_resume(tx, ctx, use, file)
        prepared = []
        limit = db.settings.max_members
        sources = Sources(db, ctx)
        remaining = limit
        cuts = {}
        evaluated = {}
        for slot in inputs:
            route = routes[slot.port]
            paths = _paths(route, set(route.paths))
            outputs = [
                o
                for o in projection
                if (o.role, o.ordinal) == (slot.role, slot.ordinal)
            ]
            if any(o.path not in paths for o in outputs):
                raise Denied(use, "field_restricted")
            plan = Plan(
                outputs=tuple(Output(key=o.key, path=paths[o.path]) for o in outputs),
                require_complete=True,
            )
            leaves = tuple(
                dict.fromkeys(
                    path
                    for o in outputs
                    for path in leaf_paths(route.descriptor.field(o.path).value, o.path)
                )
            )
            # 同一端口共享固定输入。复用求值还要求实际投影与顺序相同。
            origins = tuple(route.paths[p] for p in leaves)
            key = slot.port, frozenset(origins)
            if key not in cuts:
                access, decision = _open(tx, ctx, use, authority, route, origins)
                cuts[key] = managed.resolve_fixed(
                    tx,
                    ctx,
                    plan,
                    limit,
                    route.fixed,
                    decision,
                    access,
                    publication=route.item.requirement,
                )
            data, prior = cuts[key]
            if len(data.positions) > remaining:
                raise storage.ReadError("input_limit")
            remaining -= len(data.positions)
            shape = key, plan.projections
            if shape not in evaluated:
                result, _ = sources.evaluate_fixed(
                    tx, plan, data, prior, slot.role, slot.ordinal
                )
                evaluated[shape] = result
            else:
                result = evaluated[shape].relabel(
                    slot.role, slot.ordinal, tuple(o.key for o in outputs)
                )
            public = Plan(
                outputs=tuple(Output(key=o.key, path=o.path) for o in outputs)
            )
            schema = infer_output(
                Input(slot.role, slot.ordinal, None, route.revision, route.descriptor),
                public,
            ).descriptor
            descriptor = schema.model_copy(
                update={
                    "coverage": result.descriptor.coverage,
                    "ordered": schema.ordered and result.descriptor.ordered,
                    "key": schema.key if schema.key == result.descriptor.key else (),
                }
            )
            prepared.append(
                (
                    slot,
                    result,
                    prior,
                    descriptor,
                    (route.mapping.use.target.ref, route.mapping.decision.grant_id)
                    if route.mapping
                    else None,
                )
            )
        reviewed = {}
        approvals = tuple(
            approve_result(
                tx,
                ctx,
                result,
                recipient=use.recipient,
                prior=prior,
                reviewed=reviewed,
                file=file,
            )
            for _, result, prior, _, _ in prepared
        )
        check = Check(
            selection,
            tuple(reviewed.values()),
            tuple(r.mapping for r in routes.values() if r.mapping),
            tuple(r.item for r in routes.values() if r.item.representation),
        )
        check.review(tx, ctx)
        ref = file.original if file and file.original else uuid4()
        response = render(ref, prepared)
        delivery.prepare_supply(
            tx,
            ref,
            prepared,
            approvals,
            use.recipient,
            ctx.purpose,
            selection,
            projection,
            file,
        )
        if journal:
            journal(tx, ref)
        if not (file and file.original):
            reserve_managed(tx, ctx, ref, approvals)
    return response, ref, check
