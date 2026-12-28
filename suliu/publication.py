"""在同一事务中核实待发布的内容与原供应选择。发布不改变数据集采用，也不产生交付。"""

from dataclasses import dataclass, replace
from uuid import UUID

from . import ingestion, storage
from .datasets import review_publication
from .governance.policy import Target, Use
from .governance.records import (
    Denied,
    GrantError,
    audit,
    authorized_transaction,
    decide_use,
    require,
)
from .model.comparison import Operation, assess_contract
from .model.descriptor import Port, ServicePort
from .model.mapping import covers_projection, projection_source
from .model.registry import (
    admit_new_use,
    get_revision,
    mapping_endpoints,
    resolve_model,
)
from .service import products, releases
from .storage import ReadError


@dataclass(frozen=True)
class Input:
    port: Port
    domain: str
    dataset: UUID
    mapped_model: UUID | None = None


def _inputs(tx, ctx, target, supply, authorize, at):
    domain = ingestion.domain_of(ctx)
    if target.kind == "dataset":
        return [
            Input(
                Port(port="dataset", role="dataset", ordinal=0), ctx.domain, target.ref
            )
        ]
    if target.kind == "asset":
        storage.asset(tx, domain, target.ref, bind=True)
        return [
            Input(m, ctx.domain, m.dataset)
            for m in storage.composition_version(tx, target.ref, target.version).members
        ]

    products.product(tx, domain, target.ref, bind=True)
    version = products.service_version(tx, target.ref, target.version)
    if not any(
        s.purpose == ctx.purpose
        and s.recipient == supply.recipient
        and s.valid_from <= at
        and (
            not s.valid_until
            or supply.valid_until
            and supply.valid_until <= s.valid_until
        )
        for s in version.scopes
    ):
        raise ReadError("service_inapplicable")
    contract = get_revision(tx, domain, version.contract_revision).draft.body
    admit_new_use(tx, "binding", version.contract_revision)
    by_port = {b.port: b for b in version.bindings}
    members = {}
    mappings = {}
    result = []
    for port in contract.ports:
        link = by_port[port.port]
        source = link.source
        key = ctx.domain
        mapped = None
        if link.mapping:
            if link.mapping not in mappings:
                require(
                    tx,
                    ctx,
                    Use(
                        "compare",
                        Target(kind="revision", ref=link.mapping),
                        combine=True,
                    ),
                )
                admit_new_use(tx, "adoption", link.mapping)
                body = get_revision(tx, domain, link.mapping).draft.body
                if not covers_projection(
                    body, ctx.purpose, at, key=supply.key, until=supply.valid_until
                ):
                    raise ReadError("scope_conflict")
                mappings[link.mapping] = (body, mapping_endpoints(tx, domain, body))
            body, models = mappings[link.mapping]
            writer = projection_source(body, models, ctx.domain, port)
            if not writer:
                raise ReadError("incompatible_input")
            key, mapped = writer.domain.key, writer.revision
        if source.kind == "dataset":
            dataset = source.ref
        else:
            asset = source.ref, source.version
            if asset not in members:
                authorize(key, "asset", source.ref)
                storage.asset(tx, replace(domain, key=key), source.ref, bind=True)
                members[asset] = {
                    m.port: m.dataset
                    for m in storage.composition_version(tx, *asset).members
                }
            dataset = members[asset][source.port]
        result.append(Input(port, key, dataset, mapped))
    return result


def _compatible(tx, ctx, entry, writer):
    if entry.mapped_model:
        if entry.mapped_model != writer.revision:
            raise ReadError("incompatible_input")
    elif (
        isinstance(entry.port, ServicePort)
        and writer.revision != entry.port.model_revision
    ):
        reader = resolve_model(
            tx, ingestion.domain_of(ctx), revision=entry.port.model_revision
        )
        operations = tuple(Operation(action="read", path=p) for p in entry.port.fields)
        if writer.definition_id != reader.definition_id or any(
            a.status != "satisfied"
            for a in assess_contract(writer.descriptor, reader.descriptor, operations)
        ):
            raise ReadError("incompatible_input")


def publish(
    db,
    ctx,
    confirm,
    *,
    candidate=None,
    ref=None,
    expected=None,
    approval=None,
    quality=None,
):
    selecting = ref is not None
    action = "select_release" if selecting else "prepare_release"
    with authorized_transaction(db, ctx) as tx:
        plan = (
            releases.manifest(tx, ingestion.domain_of(ctx), ref, ctx.purpose)
            if selecting
            else candidate
        )
        target, supply = plan.target, plan.supply
        grants = {}

        def authorize(key, kind, identifier):
            use = Use(
                action, Target(kind=kind, ref=identifier), recipient=supply.recipient
            )
            local = replace(ctx, domain=key)
            if (key, use.target) not in grants:
                try:
                    grants[key, use.target] = decide_use(tx, local, use)
                except Denied as exc:
                    exc.context = local
                    raise
            return grants[key, use.target]

        authority = authorize(ctx.domain, target.kind, target.ref)
        start = tx.execute("SELECT clock_timestamp()").fetchone()[0]
        if not selecting:
            expected = plan.expected_selection
            releases.check_previous(tx, target, ctx.purpose, supply, expected, start)
        inputs = _inputs(tx, ctx, target, supply, authorize, start)
        pins = {i.port or "dataset": i for i in plan.items}
        if pins.keys() != {e.port.port for e in inputs}:
            raise ReadError("port_mismatch")
        approvals = quality or {}
        if not approvals.keys() <= {i.content for i in plan.items}:
            raise ReadError("judgment_inapplicable")
        for entry in inputs:
            authorize(entry.domain, "dataset", entry.dataset)
        storage.share_content(tx, [i.content for i in plan.items])
        reviews = {}
        items = []
        missing = {}
        evidence = []
        for entry in inputs:
            port = entry.port
            pin = pins[port.port]
            if pin.content not in reviews:
                local = replace(ctx, domain=entry.domain)
                try:
                    review = review_publication(
                        tx,
                        local,
                        entry.dataset,
                        pin.content,
                        action,
                        supply.recipient,
                        authorize(entry.domain, "dataset", entry.dataset),
                        approvals.get(pin.content),
                        db.settings.max_members,
                        pin.retain_until,
                        pin.representation,
                        virtual=pin.virtual,
                    )
                except Denied as exc:
                    exc.context = local
                    raise
                reviews[pin.content] = (entry.dataset, pin, review)
                if review.missing:
                    missing[pin.content] = review.missing
                evidence.append(
                    releases.ReleaseEvidence(
                        content=pin.content,
                        decision=review.decision,
                        judgment=review.judgment,
                        approval=approvals.get(pin.content),
                    )
                )
            else:
                dataset, prior, review = reviews[pin.content]
                if dataset != entry.dataset or (
                    pin.retain_until,
                    pin.representation,
                    pin.virtual,
                ) != (prior.retain_until, prior.representation, prior.virtual):
                    raise ReadError("content_conflict")
            if selecting and pin.requirement != review.requirement:
                raise ReadError("requirement_conflict")
            _compatible(tx, ctx, entry, review.model)
            items.append(
                releases.ReleaseItem(
                    port=port.port,
                    role=port.role,
                    ordinal=port.ordinal,
                    dataset=entry.dataset,
                    partition_key=review.scope,
                    content=pin.content,
                    model_revision=review.model.revision,
                    requirement=review.requirement,
                    representation=pin.representation,
                    retain_until=pin.retain_until,
                    virtual=pin.virtual,
                )
            )
        if selecting:
            if missing:
                raise ReadError(next(iter(missing.values()))[0])
            if tuple(items) != plan.items:
                raise ReadError("content_conflict")
        admit_new_use(tx, "adoption", *(i.model_revision for i in items))
        at = tx.execute("SELECT clock_timestamp()").fetchone()[0]
        if (
            any(d.expires <= at for d in grants.values())
            or selecting
            and any(r.expires <= at for _, _, r in reviews.values())
        ):
            raise ReadError("authority_expired")
        decision = audit(
            tx,
            ctx,
            Use(action, Target(kind=target.kind, ref=target.ref)),
            "allowed",
            authority.grant_id,
            recipient=supply.recipient,
            scopeKey=supply.key,
            approval=approval,
            reviews=[str(e.decision) for e in evidence],
            grants=[str(g.grant_id) for g in grants.values()],
        )
        if selecting:
            return confirm(
                releases.select(tx, plan, expected, approval, decision, evidence, at)
            )
        document = releases.prepare(tx, candidate, ctx.purpose, items, decision)
        return confirm(releases.PreparedRelease(manifest=document, missing=missing))


def verify(db, ctx, ref, scope_key, recipient, previous, approval, confirm):
    with authorized_transaction(db, ctx) as tx:
        document = releases.manifest(tx, ingestion.domain_of(ctx), ref, ctx.purpose)
        target = document.target
        require(
            tx,
            ctx,
            Use(
                "verify_release",
                Target(kind=target.kind, ref=target.ref),
                recipient=recipient,
            ),
        )
        if (document.supply.key, document.supply.recipient) != (scope_key, recipient):
            raise ReadError("not_found")
        return confirm(releases.lookup(tx, document, previous, approval))


def stop(db, ctx, ref, body, confirm):
    with authorized_transaction(db, ctx) as tx:
        doc = releases.manifest(tx, ingestion.domain_of(ctx), ref, ctx.purpose)
        if (doc.supply.key, doc.supply.recipient) != (body.scope_key, body.recipient):
            raise ReadError("not_found")
        use = Use(
            "withdraw_release",
            Target(kind=doc.target.kind, ref=doc.target.ref),
            recipient=body.recipient,
        )
        authority = decide_use(tx, ctx, use)
        if body.issued_at > tx.execute("SELECT clock_timestamp()").fetchone()[0]:
            raise GrantError("future_instruction")
        decision = audit(
            tx,
            ctx,
            use,
            "allowed",
            authority.grant_id,
            release=str(ref),
            **body.model_dump(mode="json", by_alias=True),
        )
        return confirm(
            releases.stop(tx, doc, body.selection, decision, body.allow_prepared)
        )
