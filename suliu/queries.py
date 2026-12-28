"""协调能力发现、即时求值和交付。HTTP 响应在事务结束后发送。"""

from dataclasses import dataclass, replace
from uuid import UUID, uuid4

from . import identities, ingestion, managed, storage, supply
from .access import approve_result, bind_resume, origin
from .analysis.exploration import features
from .analysis.methods import is_measure
from .computation.plan import CalculationError, Output, Plan, bind_slice, operations
from .computation.retrieval import Space, vector_extension
from .context import RequestContext
from .database import Database, Session
from .governance.policy import Combination, Target, Use
from .governance.records import (
    Denied,
    audit,
    authorized_transaction,
    decide_use,
    discovery_actions,
    list_candidates,
    listed,
    owns_approval,
    recheck,
    require,
)
from .handoffs import Dispatch, reserve_managed, verify_processed
from .model.comparison import Operation
from .model.descriptor import Array, DecimalType, MappingBody, Spec
from .model.mapping import MappingRequest, resolve_mapping
from .model.registry import (
    admit_new_use,
    get_revision,
    is_historical,
    resolve_model,
    retirements,
)
from .model.targets import Reference
from .service import delivery, exchange, releases
from .service.description import calculation_input, output_description, published
from .sources import Sources, SourceTarget, readable, source_input


def _target(ref):
    return Target(kind="submission", ref=ref)


def root_operations(db: Database, ctx: RequestContext):
    with db.transaction() as tx:
        actions, targets = discovery_actions(tx, ctx)
        available = releases.active_targets(tx, ctx, targets)
        if available:
            actions.add("query")
        return actions, available


def catalog(
    db: Database,
    ctx: RequestContext,
    cursor: UUID | None,
    limit: int,
    kind="source_slice",
):
    entries = []
    last = None
    with db.transaction() as tx:
        after = cursor
        while True:
            rows = list_candidates(tx, ctx, after, limit + 1, kind)
            if not rows:
                return entries, None
            domain = ingestion.domain_of(ctx)
            refs = [row[1] for row in rows]
            origins = (
                ingestion.submission_origins(tx, domain, refs)
                if kind == "source_slice"
                else storage.managed_origins(tx, domain, refs, kind)
            )
            for grant, ref, revision in listed(tx, ctx, rows, origins):
                if revision is None:  # 分区模型尚未统一，没有可直接打开的整版。
                    continue
                if len(entries) == limit:
                    return entries, last
                last = grant
                target = (
                    SourceTarget(ref)
                    if kind == "source_slice"
                    else managed.Current(kind=kind, ref=ref)
                    if kind == "dataset"
                    else managed.Content(kind=kind, ref=ref, dataset=origins[ref][0][0])
                )
                entries.append((target, revision))
            if len(rows) <= limit:
                return entries, None
            after = rows[-1][0]


def describe_target(tx: Session, ctx: RequestContext, ref: UUID, revision: UUID | None):
    item, model = source_input(tx, ctx, ref)
    use = Use(
        "discover",
        _target(ref),
        binding_revision=item.binding.revision,
        input_positions=item.batch.valid,
    )
    decision = decide_use(tx, ctx, use, ancestors=origin(item, model))
    p = decision.permissions
    if revision is not None and revision != model.revision:
        raise ingestion.IntakeError("revision_conflict")
    descriptor = published(model.descriptor, p.describe) if p.describe else None
    return item, model, decision, descriptor


def _spaces(tx, ctx, revision, projected):
    """只列本用途、同一模型版且两条输入路径都可用的已登记空间。"""
    if not any(
        isinstance(v, Array) and v.items.type in ("decimal", "integer")
        for v in projected.values()
    ):
        return []
    try:
        vector_extension(tx)
    except CalculationError:
        return []
    rows = tx.execute(
        """SELECT s.id, s.definition FROM storage.search_space s
           JOIN model.domain d ON d.id=s.domain_id
           WHERE d.organization=%s AND d.domain_key=%s AND s.purpose=%s
             AND s.model_revision=%s ORDER BY s.id""",
        (ctx.identity.organization, ctx.domain, ctx.purpose, revision),
    )
    result = []
    for ref, definition in rows:
        space = Space.model_validate(definition)
        if space.vector_path in projected and space.space_path in projected:
            result.append(
                {
                    "space": str(ref),
                    "dimensions": space.dimensions,
                    "metric": space.metric,
                    "normalization": space.normalization,
                    "queryEncoder": space.query_encoder,
                    "preprocessing": space.preprocessing,
                    "vectorPath": space.vector_path,
                    "spacePath": space.space_path,
                }
            )
    return result


def _analysis_parameters(model, projected):
    scalar = [p for p, v in projected.items() if v.type not in ("object", "array")]
    measures = [p for p in scalar if p not in model.key and is_measure(projected[p])]
    time = [p for p in scalar if projected[p].type in ("date", "instant")]
    additive = [
        p
        for p in measures
        if isinstance(projected[p], DecimalType) and projected[p].additive
    ]
    parameters = {}
    if scalar:
        parameters["frequency"] = {"measure": scalar}
    if measures:
        parameters["describe"] = parameters["anomaly"] = {"measure": measures}
        if time:
            parameters["trend"] = {"measure": measures, "by": time}
        if additive:
            parameters["contribution"] = {
                "measure": additive,
                "by": scalar,
                "comparison.path": scalar,
            }
    return parameters


@dataclass(frozen=True)
class ProcessingOptions:
    fields: dict
    operands: dict
    offers: dict


def processing_options(tx, ctx, model, kind, revision, p, operation, *, actions=None):
    """现有输入可供哪些操作使用。仅从可投影的路径推导，不取样或预留额度。"""
    ops = operations(model, p.project, p.expression)
    operands = calculation_input(p)
    ops["filters"] = operands["filters"]
    options = ProcessingOptions(ops, operands, {})
    if operation not in (
        None,
        "analyze",
        "explore",
        "profile",
        "search",
        "evaluate",
        "call",
    ):
        return options
    if not (p.project or p.expression or p.masks or p.count):
        return options
    if actions is None:
        actions, _ = discovery_actions(tx, ctx)
    offers = options.offers
    requested = actions if operation is None else actions & {operation}
    for action in requested & {"evaluate", "call"}:
        offers[action] = {
            "inputKey": "source.role,source.ordinal",
            "required": [
                "definition" if action == "evaluate" else "revision",
                "outputs",
            ],
            "queryKind": "calculation",
            "queryMode": "inline",
        }
    if not ops["project"] or not requested & {
        "analyze",
        "explore",
        "profile",
        "search",
    }:
        return options
    projected = {path: model.field(path).value for path in ops["project"]}
    if "analyze" in requested and (
        parameters := _analysis_parameters(model, projected)
    ):
        offers["analyze"] = {
            "methods": list(parameters),
            "parameters": parameters,
            "maxFilters": int(bool(p.filters) and kind != "result"),
        }
    if requested & {"explore", "profile"}:
        # 显式路径还允许测量文本和数组的长度。未列路径时执行端跳过这两类。
        available = features(
            model, p.project & p.describe & p.disclose, tuple(projected), profile=True
        )
        for action in requested & {"explore", "profile"}:
            if action == "explore" and kind == "result":
                continue
            fields = [
                f for f in available if action == "profile" or f.kind != "presence"
            ]
            if not fields:
                continue
            offers[action] = {
                "paths": [f.path for f in fields],
                "explicitPaths": [f.path for f in fields if f.kind == "length"],
                "budgetUnits": ["observations", "evaluations"],
            }
    if kind == "result":
        return options
    if "search" in requested:
        text = [path for path, v in projected.items() if v.type == "text"]
        spaces = _spaces(tx, ctx, revision, projected)
        required = {}
        if text:
            required["full_text"] = ["text", "query"]
        if spaces:
            required["vector"] = ["vector.space", "vector.values"]
            if text:
                required["hybrid"] = required["full_text"] + required["vector"]
        if required:
            offers["search"] = {
                "kind": "search",
                "methods": list(required),
                "required": required,
                "textPaths": text,
                "vectorSpaces": spaces,
                "maxFilters": int(bool(p.filters)),
            }
    return options


def capabilities(
    db: Database, ctx: RequestContext, target, revision: UUID | None, operation=None
):
    with authorized_transaction(db, ctx) as tx:
        if isinstance(target, SourceTarget):
            item, model, decision, descriptor = describe_target(
                tx, ctx, target.ref, revision
            )
        else:
            item = None
            target, model, decision = managed.describe(
                tx, ctx, target, db.settings.max_members
            )
            if revision is not None and revision != model.revision:
                raise ingestion.IntakeError("revision_conflict")
            shown = decision.permissions.describe
            descriptor = published(model.descriptor, shown) if shown else None
        p = decision.permissions
        constraints = {
            "expires": decision.expires,
            "maxMembers": db.settings.max_members,
        }
        options = None
        if descriptor and p.recipient == ctx.identity.response_recipient:
            if p.max_members is not None:
                constraints["maxMembers"] = min(
                    constraints["maxMembers"], p.max_members
                )
            if not item or readable(tx, item, p, db.settings.max_members):
                options = processing_options(
                    tx, ctx, model.descriptor, target.kind, model.revision, p, operation
                )
        return target, model.revision, descriptor, p.actions, constraints, options


def revision_info(db, ctx, rev, ref):
    with authorized_transaction(db, ctx) as tx:
        if ref is None:
            require(tx, ctx, Use("describe_revision", Target(kind="revision", ref=rev)))
            revision = get_revision(tx, ingestion.domain_of(ctx), rev)
            body = revision.draft.body
            if isinstance(body, MappingBody):
                for domain, ref_id in dict.fromkeys(
                    (end.domain, end.revision) for end in (body.source, body.target)
                ):
                    require(
                        tx,
                        replace(ctx, domain=domain),
                        Use("describe_revision", Target(kind="revision", ref=ref_id)),
                    )
            return {
                "revision": rev,
                "issued": revision.issued,
                "definitionRef": revision.definition_id,
                "number": revision.number,
                "historical": is_historical(tx, revision),
                "retirements": retirements(tx, rev),
                "definition": revision.draft.model_dump(mode="json", by_alias=True),
            }
        _, model, _, descriptor = describe_target(tx, ctx, ref, rev)
        if not descriptor:
            raise Denied(
                Use("describe", _target(ref)), "operation_not_granted", visible=True
            )
        return {
            "revision": rev,
            "structureVersion": model.structure_version,
            "semanticVersion": model.semantic_version,
            "descriptor": descriptor.model_dump(mode="json", by_alias=True),
        }


class Admission(Spec):
    """内部准入依据。两端有权才能得到此结果，不能作为交付凭据。"""

    mapping_status: str
    direction: str | None
    identity_status: str | None
    identity_decision: UUID | None
    requirements: tuple[str, ...]
    admitted: bool


def _occurrence(fixed, proof):
    # 仅当切面确定落在单一来源发生上，才能使用一项实体结论。不可用一对样本替代整批。
    if len(fixed.positions) != 1:
        return None
    part = next(p for p in fixed.parts if p.positions)
    if part.scope.internal:
        return None
    submission, position = (
        proof.processing.member_origin
        if proof.processing
        else (part.submission, part.positions[0])
    )
    return identities.IdentityEnd(
        domain=fixed.model.domain.key,
        submission=submission,
        position=position,
    )


def _identity(tx, ctx, prepared, mapping, scope, valid_at, missing):
    if not missing.intersection({"identity_link", "source_identity"}):
        return None
    ends = tuple(_occurrence(f, p) for _, f, p in prepared)
    if "identity_link" in missing and scope and all(ends):
        pair = identities.IdentityPair(left=ends[0], right=ends[1], scope_key=scope)
        try:
            result = identities.resolve_in(tx, ctx, pair, valid_at=valid_at)
        except ingestion.IntakeError as exc:
            if str(exc) != "source_pair_required":
                raise
            return None
        if result.status == "same":
            missing.discard("identity_link")
            missing.discard("source_identity")
        return result
    if "source_identity" in missing:
        required = [
            end
            for end, side in zip(ends, (mapping.writer, mapping.reader), strict=True)
            if side.identity == "source_object"
        ]
        if all(required):
            refs = {(e.submission, e.position) for e in required}
            facts = ingestion.source_facts(tx, refs, valid_at, None, at_point=True)
            if len(facts) == len(refs) and all(ok for _, _, ok in facts.values()):
                missing.remove("source_identity")
    return None


def admit_combination(
    db: Database, ctx: RequestContext, combination: Combination, valid_at
) -> Admission:
    """核对两端的输入、各域许可和证据。未启用的关联不读取数据，也不生成交付。"""
    left, right = combination.inputs
    recipient = ctx.identity.response_recipient
    with authorized_transaction(db, ctx) as tx:
        prepared = []
        for end in combination.inputs:
            local = replace(ctx, domain=end.domain)
            target = (
                SourceTarget(end.target.ref)
                if isinstance(end.target, Reference)
                else end.target
            )
            plan = Plan(
                outputs=tuple(
                    Output(path=path, key=str(i))
                    for i, path in enumerate(end.projection)
                )
            )
            try:
                fixed, proof = Sources(db, local).prepare_in(
                    tx, target, plan, recipient, end.revision, match_keys=end.keys
                )
            except Denied as failure:
                failure.context = local
                failure.use = replace(
                    failure.use, combination=combination, valid_at=valid_at
                )
                raise
            bind_slice(plan, fixed, end.role, end.ordinal)
            prepared.append((local, fixed, proof))
        permissions = []
        for i, (local, fixed, proof) in enumerate(prepared):
            end = combination.inputs[i]
            use = Use(
                "combine",
                Target(kind="revision", ref=end.revision),
                fields=tuple(proof.decision.dependencies),
                recipient=recipient,
                other_target=prepared[1 - i][2].use.target,
                combination=combination,
                valid_at=valid_at,
            )
            try:
                decision = decide_use(tx, local, use, ancestors=(combination.mapping,))
            except Denied as failure:
                failure.context = local
                raise
            permissions.append(decision.grant_id)

        # 映射属端点域时，已随端点祖先引用核禁令。第三域只在本次组合解释时核组合禁令。
        if ctx.domain not in (left.domain, right.domain):
            require(
                tx,
                ctx,
                Use(
                    "compare",
                    Target(kind="revision", ref=combination.mapping),
                    combine=True,
                    combination=combination,
                    valid_at=valid_at,
                ),
            )
        revision = get_revision(tx, ingestion.domain_of(ctx), combination.mapping)
        if not revision.issued or not isinstance(revision.draft.body, MappingBody):
            raise ingestion.IntakeError("invalid_mapping")
        admit_new_use(tx, "adoption", combination.mapping)
        request = MappingRequest(
            revisions=(combination.mapping,),
            writer_domain=left.domain,
            reader_domain=right.domain,
            writer_role=left.role,
            reader_role=right.role,
            target_grain=combination.target_grain,
            valid_at=valid_at,
            scope_key=combination.scope_key,
        )
        slices = tuple(f for _, f, _ in prepared)
        models = tuple(
            f.model
            if e.revision == f.model.contract_revision
            else replace(f.model, contract_revision=None)
            for e, f in zip(combination.inputs, slices, strict=True)
        )
        mapping = resolve_mapping(
            *models,
            request,
            tuple(Operation(action=combination.operation, path=p) for p in left.keys),
            ctx.purpose,
            {combination.mapping: revision.draft.body},
        )
        missing = set(mapping.requirements)
        identity = None
        if mapping.status != "resolved":
            missing.update(mapping.reasons)
            for field in mapping.fields:
                missing.update(field.missing, field.conflicts)
        elif tuple(f.target for f in mapping.fields) != right.keys:
            mapping = mapping.model_copy(update={"status": "conflict"})
            missing.add("field_correspondence")
        else:
            identity = _identity(
                tx, ctx, prepared, mapping, combination.scope_key, valid_at, missing
            )
        result = Admission(
            mapping_status=mapping.status,
            direction=mapping.direction,
            identity_status=identity.status if identity else None,
            identity_decision=identity.record.decision
            if identity and identity.record
            else None,
            admitted=mapping.status == "resolved" and not missing,
            requirements=tuple(sorted(missing | {"join_operator"})),
        )
        audit(
            tx,
            ctx,
            Use("combine", Target(kind="revision", ref=combination.mapping)),
            "allowed" if result.admitted else "unresolved",
            combination=combination.model_dump(
                mode="json", by_alias=True, exclude_defaults=True
            ),
            validAt=valid_at.isoformat(),
            recipient=recipient,
            admission=result.model_dump(mode="json", by_alias=True),
            inputs=[
                {
                    "read": str(proof.ref),
                    "grant": str(grant),
                    "contents": [str(g.content) for g in fixed.selections]
                    if proof.processing
                    else [],
                }
                for (_, fixed, proof), grant in zip(prepared, permissions, strict=True)
            ],
        )
        return result


def deliver(
    db: Database,
    ctx: RequestContext,
    target: SourceTarget | managed.ManagedTarget,
    revision: UUID | None,
    plan: Plan,
    render,
    file=None,
    *,
    journal=None,
):
    recipient = ctx.identity.response_recipient
    with authorized_transaction(db, ctx) as tx:
        if file and file.original:
            resource = (
                _target(target.ref)
                if isinstance(target, SourceTarget)
                else Target(kind=target.kind, ref=target.ref)
            )
            ctx = bind_resume(tx, ctx, Use("disclose", resource), file)
        result, prior = Sources(db, ctx).evaluate_in(
            tx, target, plan, recipient=recipient, revision=revision
        )
        ref = file.original if file and file.original else uuid4()
        approval = approve_result(
            tx, ctx, result, recipient=recipient, prior=prior, file=file
        )
        # 只在当前可说明范围内编码。超限时与发放决定一起回滚。
        descriptor = output_description(result, approval.visible)
        response = render(result, ref, descriptor, bool(approval.visible))
        delivery.prepare(
            tx, ref, result, recipient, ctx.purpose, approval.ref, descriptor, file
        )
        if not (file and file.original):
            reserve_managed(tx, ctx, ref, (approval,))
            if journal:
                journal(tx, ref)
    return response, ref, approval


def check_send(db, ctx, ref, approval, agreed=False, *, body: bool):
    """交接已提交。只在尚可中止的传输边界复核原决定，不创建第二次披露。"""
    with authorized_transaction(db, ctx) as tx:
        if isinstance(approval, Dispatch):
            approval.review(tx, ctx)
            approvals = approval.parts
        elif isinstance(approval, supply.Check):
            approvals = ((ctx, item) for item in approval.disclosures)
        else:
            approvals = ((ctx, approval),)
        for local, part in approvals:
            use = part.use
            if part.origin:
                from .computation.plan import CalculationError

                try:
                    part.origin.review(tx, coordinate=body)
                except CalculationError as exc:
                    raise Denied(use, str(exc)) from None
            if part.processing:
                part.processing.review(tx, local, coordinate=body)
            elif body and use.target.kind == "submission":
                ingestion.share_origin(
                    tx, part.ancestors[0], use.binding_revision, use.target.ref
                )
            current = recheck(
                tx,
                local,
                use,
                part.decision,
                part.ancestors,
                source_domain=part.processing.principal.domain
                if part.processing
                else None,
            )
            if not part.visible <= current.permissions.describe:
                raise Denied(use, "approval_changed", current.grant_id, visible=True)
        if isinstance(approval, supply.Check):
            approval.review(tx, ctx, prepared=True)
        if agreed:
            from .feedback import recheck_delivery

            recheck_delivery(tx, ctx, ref)
        if body:
            delivery.release_body(tx, ref)


def observe(db: Database, ref: UUID, interruption: str | None, sent: int, attempt=None):
    with db.transaction() as tx:
        if attempt:
            return exchange.observe(tx, ref, attempt, interruption, sent)
        delivery.observe(tx, ref, interruption, sent)


def verify(db: Database, ctx: RequestContext, ref: UUID):
    from .feedback import evidence

    with authorized_transaction(db, ctx) as tx:
        detail = verify_in(tx, ctx, ref)
        if feedback := evidence(
            tx, ctx, ref, complete=detail["observation"] == "complete"
        ):
            detail["feedback"] = feedback
        return detail


def verify_in(tx: Session, ctx: RequestContext, ref: UUID):
    row = delivery.lookup(tx, ref)
    if not row:
        raise ingestion.IntakeError("not_found")
    (
        submission,
        revision,
        recipient,
        purpose,
        interruption,
        confirmed,
        size,
        seen,
        count,
        coverage,
        truncated,
        approval,
        dataset,
        content,
        selection,
        scope,
        actual,
        supply_selection,
        release,
        target_kind,
        target_ref,
        ports,
        manifest,
        facts,
        processing,
        provided,
    ) = row
    if processing:
        target = {"kind": "evaluation", "ref": ref}
        lookup = Target(kind="domain")
    elif supply_selection:
        target = supply.SupplyTarget(kind=target_kind, ref=target_ref)
        lookup = Target(kind=target_kind, ref=target_ref)
    elif submission:
        target, lookup = SourceTarget(submission), _target(submission)
    elif selection:
        basis = actual[0].get("timeBasis", {})
        target = managed.Current(
            kind="dataset",
            valid_at=basis.get("validAt"),
            known_at=basis.get("knownAt"),
            ref=dataset,
            scope_key=scope
            if len({entry["scopeKey"] for entry in actual}) == 1
            else None,
        )
        lookup = Target(kind="dataset", ref=dataset)
    else:
        target = managed.Content(kind="content", ref=content, dataset=dataset)
        lookup = Target(kind="content", ref=content)
    use = Use("verify_delivery", lookup)
    if (
        purpose != ctx.purpose
        or recipient != ctx.identity.response_recipient
        or not owns_approval(tx, ctx, approval)
    ):
        raise Denied(use, "unknown_delivery")
    if processing or supply_selection:
        ancestors, binding = (), None
    elif submission:
        ancestors, binding = ingestion.submission_origins(
            tx, ingestion.domain_of(ctx), [submission]
        )[submission]
    else:
        model = resolve_model(tx, ingestion.domain_of(ctx), revision=revision)
        ancestors, binding = (dataset, model.definition_id, revision), None
    try:
        if processing:
            verify_processed(tx, ctx, ref)
        else:
            require(
                tx,
                ctx,
                Use("verify_delivery", lookup, binding_revision=binding),
                ancestors=ancestors,
            )
    except Denied as exc:
        exc.visible = False
        raise
    detail = {
        "deliveryRef": ref,
        "target": target,
        **({"contents": actual} if actual and not processing else {}),
        **(
            {
                "supplySelection": supply_selection,
                "release": release,
                "ports": ports,
            }
            if supply_selection
            else {"processing": processing, "provided": provided}
            if processing
            else {"revision": revision}
        ),
        "purpose": purpose,
        "recipient": recipient,
        "boundary": "asgi.response.body",
        "evidence": "L0" if confirmed else None,
        "observation": "complete" if confirmed else interruption or "unconfirmed",
        "confirmedAt": confirmed,
        "observedBytes": size if confirmed else seen,
        "providedMembers": count if confirmed else None,
        "authorizedMembers": count,
        "coverage": coverage,
        "truncated": truncated,
        "missing": [] if confirmed else ["complete_response"],
    }
    if manifest:
        info = exchange.progress(manifest, facts)
        detail["file"] = info
        if confirmed:
            detail["providedMembers"] = info["providedMembers"]
            if info["missing"]:
                detail["observation"] = "partial"
                detail["missing"].append("volumes")
        if facts["pending"]:
            detail["missing"].append("transmission_confirmation")
    return detail
