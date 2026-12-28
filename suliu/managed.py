"""固定受管输入。按目标许可确定受托身份，再按版本组成核对各来源的授权。"""

from dataclasses import replace
from typing import NamedTuple
from uuid import UUID

from . import ingestion, storage
from .access import Processing, Projection, expand, origin
from .context import Identity, RequestContext
from .governance.policy import NO_CONTROLS, Target, Use
from .governance.records import Denied, audit, decide_processing, decide_use
from .model.registry import ResolvedModel, resolve_inputs, resolve_model
from .model.targets import Content, Current

type ManagedTarget = Current | Content


class Selection(NamedTuple):
    model: ResolvedModel
    groups: tuple[storage.Selection, ...]
    parts: dict[UUID, tuple[storage.SourcePart, ...]]
    parents: tuple[UUID, ...]


def identify(tx, ctx, target, *, replay=False, snapshot=None):
    domain = ingestion.domain_of(ctx)
    if isinstance(target, Content):
        parent, revision, count, scope = storage.content_target(
            tx, domain, target.ref, adopted=True
        )
        if parent != target.dataset:
            raise storage.ReadError("not_found")
        model = resolve_model(tx, domain, revision=revision)
        selections = (storage.Selection(parent, target.ref, scope, None, 0, count),)
        parts = {target.ref: storage.composition(tx, target.ref)}
    else:
        parent = target.ref
        dataset = storage.dataset(tx, domain, parent)
        scopes = (
            (target.scope_key,) if target.scope_key else dataset.partitions or ("",)
        )
        if replay and not target.selections:
            raise storage.ReadError("selection_conflict")
        selected = (
            snapshot
            if snapshot is not None
            else storage.heads(
                tx,
                dataset.id,
                target.known_at,
                anchors=list(target.selections) if replay else None,
            )
        )
        available = all(k in selected for k in scopes)
        revisions = (
            {selected[k].model for k in scopes}
            if available
            else {dataset.model_revision}
        )
        if len(revisions) != 1:
            raise storage.ReadError("incompatible_input")
        model = resolve_model(tx, domain, revision=revisions.pop())
        selections, parts = (
            storage.resolve_scopes(
                tx,
                dataset,
                scopes,
                target.valid_at,
                target.known_at,
                selected,
                model.descriptor.ordered,
            )
            if available
            else ((), {})
        )
    parents = (
        model.revision,
        model.definition_id,
        parent,
        *storage.selected_contents(selections),
    )
    return Selection(model, selections, parts, parents)


def _content_positions(groups):
    if not any(g.locals is not None for g in groups):
        return None
    by_content = {}
    for g in groups:
        by_content.setdefault(g.content, set()).update(g.locals)
    return by_content


def _anchors(groups):
    return tuple(
        dict.fromkeys(g.basis.selection if g.basis else g.adoption for g in groups)
    )


def processing(
    tx, ctx, selection, decision, use, *, discover=False, trail=(), publication=None
):
    model, selections, parts, parents = selection
    ctx = replace(ctx, domain=model.domain.key)
    p = decision.permissions
    if p.processor:
        principal = replace(
            ctx,
            identity=Identity(
                organization=ctx.identity.organization, **p.processor.model_dump()
            ),
        )
    else:
        principal = ctx
    # 对齐获准的逻辑位置与每一项真实字段贡献。只读取需要参与本次求值的提交。
    selected = []
    positions = []
    requested = {}
    # 当前授权可能绑定在后来的模型上。历史版不能忽略无法解释的内部条件。
    try:
        for condition in p.internal:
            condition.bind(model.descriptor)
    except (KeyError, TypeError, ValueError):
        raise Denied(
            use, "unproven_condition", decision.grant_id, visible=bool(p.describe)
        ) from None
    qualifiers = tuple(c.path for c in p.internal)
    wanted = set(qualifiers)
    if discover:
        wanted.update(p.project | p.expression)
        wanted.update(c.path for c in p.filters)
        wanted.update(m.path for m in p.masks)
    else:
        wanted.update((*use.fields, *use.operands))
        if use.predicate:
            wanted.add(use.predicate.path)
    member_origin = None
    productions = []
    for index, group in enumerate(selections):
        offset = group.start
        if not parts[group.content]:
            from .derived import material

            produced = material(
                tx,
                ctx,
                group.content,
                model=model,
                virtual=group.count is None,
                trail=trail,
                publication=publication,
            )
            productions.append(produced)
            if produced.size is None and (
                group.locals is not None
                or len(selections) > 1
                and p.positions is not None
            ):
                raise storage.ReadError("insufficient_evidence")
            local = (
                group.locals if group.locals is not None else range(produced.size or 0)
            )
            pairs = [
                (offset + i, pos)
                for i, pos in enumerate(local)
                if p.positions is None or offset + i in p.positions
            ]
            logical = tuple(item[0] for item in pairs)
            positions.extend(logical)
            if produced.coverage != "complete" and not p.allow_partial:
                raise storage.ReadError("incomplete_batch")
            scope = storage.ReadScope(
                frozenset(use.fields),
                p.positions,
                p.allow_partial,
                p.max_members or tx.settings.max_members,
                p.internal,
                use.predicate,
                expressions=use.operands,
            )
            segment = storage.ComputedPart(
                model, tuple(pos for _, pos in pairs), produced.coverage, scope, index
            )
            selected.append((index, segment, logical))
            continue
        for part in group.parts(parts[group.content]):
            indices = [
                i
                for i in range(len(part.positions))
                if p.positions is None or offset + i in p.positions
            ]
            logical = tuple(offset + i for i in indices)
            offset += len(part.positions)
            if not indices and part.positions:
                continue
            positions.extend(logical)
            # 身份由主段决定。实际字段可能全部来自补充段，不能用它代替当前成员。
            if use.match_keys and len(logical) == 1:
                member_origin = (part.submission, part.positions[indices[0]])
            relevant = [
                s
                for s in part.select(indices).sources
                if s.fields is None or s.fields & wanted
            ]
            if not wanted and (use.controls.counted or discover and p.count):
                relevant = [part.select(indices).sources[0]]
            if not relevant:
                raise storage.ReadError("field_restricted")
            for src in relevant:
                requested.setdefault(src.submission, []).append(src)
            selected.append(
                (index, replace(relevant[0], others=tuple(relevant[1:])), logical)
            )
    basis = selections[0].basis
    membership = storage.membership_sources(
        tx,
        {g.basis.content if g.basis else g.content for g in selections},
        basis.valid_at if basis else None,
    )
    items = (
        ingestion.get_submissions(
            tx, model.domain, requested.keys() | membership.keys()
        )
        if requested or membership
        else {}
    )
    writers = (
        resolve_inputs(tx, model, {item.binding.contract for item in items.values()})
        if items
        else {}
    )
    inputs = []
    for ref, item in items.items():
        actual, paths, field_positions = storage.source_scope(
            requested.get(ref, ()), wanted, membership.get(ref)
        )
        paths = set(paths)
        fields = tuple(path for path in use.fields if path in paths)
        expressions = tuple(path for path in use.expressions if path in paths)
        controls = use.controls.within(paths, members=ref in requested)
        source = Use(
            "process",
            Target(kind="submission", ref=ref),
            fields=fields,
            expressions=expressions,
            field_positions=field_positions,
            predicate=use.predicate
            if use.predicate and use.predicate.path in paths
            else None,
            recipient=use.recipient
            if fields or expressions or controls.counted or controls.masks
            else None,
            controls=controls,
            binding_revision=item.binding.revision,
            positions=actual,
            input_positions=actual,
            membership=item.change.action if ref in membership else None,
            combine=len(items) > 1,
            other_target=Target(kind="dataset", ref=selections[0].dataset),
            qualifiers=tuple(path for path in qualifiers if path in paths),
            match_keys=tuple(path for path in use.match_keys if path in paths),
        )
        inputs.append((source, origin(item, writers[item.binding.contract])))
    visible = bool(p.describe or "list" in p.actions)
    grants = (
        decide_processing(
            tx, principal, inputs, consumer=ctx, discover=discover, visible=visible
        )
        if inputs
        else {}
    )
    proof = Processing(
        principal,
        inputs,
        grants,
        selections,
        parents,
        visible,
        membership,
        member_origin if len(positions) == 1 else None,
        tuple(productions),
    )
    return proof, selected, positions, items, writers


def expand_values(tx, fixed, projection, *, budget=None):
    """在全部输入获准后才求值。未求值的成员数未知，不能当作已证空集。"""
    virtual = {p.content: p for p in projection.processing.computed if p.size is None}
    if not virtual:
        return fixed
    from .computation.relation_types import Budget

    budget = budget or Budget.start(tx.settings)
    p = projection.decision.permissions
    upper = min(tx.settings.max_members, p.max_members or tx.settings.max_members)
    groups = []
    results = {}
    start = 0
    for group in fixed.selections:
        size = group.count
        if group.content in virtual:
            value, evidence = virtual[group.content].evaluate(
                tx, fixed.model, budget=budget
            )
            size = len(value.members)
            if value.descriptor.coverage != "complete" and not p.allow_partial:
                raise storage.ReadError("incomplete_batch")
            results[group.content] = (value, evidence)
        groups.append(replace(group, count=size, start=start))
        start += size
    segments = []
    positions = []
    for part in fixed.parts:
        group = groups[part.group]
        if group.content in virtual:
            value, evidence = results[group.content]
            chosen = tuple(
                i
                for i in range(group.count)
                if p.positions is None or group.start + i in p.positions
            )
            part = replace(
                part,
                positions=chosen,
                coverage=value.descriptor.coverage,
                values=value.members,
                evaluation=evidence,
            )
            positions.extend(group.start + i for i in chosen)
        segments.append(part)
    actual = storage.compose_slice(
        tuple(segments),
        target=fixed.model,
        content=fixed.content,
        max_members=upper,
        ordered=fixed.descriptor.ordered,
    )
    return replace(
        actual,
        selections=tuple(groups),
        decision_ref=fixed.decision_ref,
        positions=tuple(positions) if p.positions is not None else actual.positions,
    )


def describe(tx, ctx, target, limit, *, identified=None):
    selection = identified or identify(tx, ctx, target)
    _model, groups, _, parents = selection
    use = Use(
        "discover",
        Target(kind=target.kind, ref=target.ref),
        content_positions=_content_positions(groups),
    )
    decision = decide_use(tx, ctx, use, ancestors=parents)
    return describe_fixed(tx, ctx, target, limit, selection, decision, use)


def describe_fixed(
    tx, ctx, target, limit, selection, decision, use, *, publication=None
):
    model, groups, _, _ = selection
    p = decision.permissions
    if isinstance(target, Current):
        target = target.model_copy(update={"selections": _anchors(groups)})
    if not groups:
        return (
            target,
            model,
            replace(
                decision,
                permissions=p.model_copy(
                    update={
                        "project": frozenset(),
                        "expression": frozenset(),
                        "masks": frozenset(),
                        "count": False,
                    }
                ),
            ),
        )
    if not p.describe or p.recipient != ctx.identity.response_recipient:
        return target, model, decision
    try:
        proof, selected, positions, items, _ = processing(
            tx, ctx, selection, decision, use, discover=True, publication=publication
        )
        if (
            len(_anchors(groups)) > 1
            and (model.descriptor.key or model.descriptor.ordered)
        ) or len(positions) > min(limit, p.max_members or limit):
            raise storage.ReadError("input_limit")
        storage.resolve_locations(
            tx,
            [
                (index, part.submission, part.positions, logical)
                for index, part, logical in selected
                if groups[index].count is not None
            ],
            groups,
        )
        for _, part, _ in selected:
            if isinstance(part, storage.ComputedPart):
                continue
            for src in part.sources:
                auth = proof.grants[src.submission].permissions
                if (
                    part.coverage != "complete"
                    and not (p.allow_partial and auth.allow_partial)
                    or src.fields is not None
                    and any(c.path not in src.fields for c in auth.internal)
                ):
                    raise storage.ReadError("not_available")
        project, expression = p.project, p.expression
        masks, count = p.masks, p.count
        filters = []
        for condition in p.filters:
            try:
                condition.bind(model.descriptor)
            except (KeyError, TypeError, ValueError):
                continue
            filters.append(condition)
        filters = tuple(filters)
        expires = decision.expires
        for inp, _ in proof.inputs:
            ref = inp.target.ref
            grant = proof.grants[ref]
            source = grant.permissions

            def contributes(path, scopes=inp.field_positions):
                return scopes is None or bool(scopes.get(path))

            if items[ref].batch.coverage != "complete" and not (
                p.allow_partial and source.allow_partial
            ):
                raise storage.ReadError("not_available")
            if source.recipient != p.recipient and any(
                contributes(f) for f in project | expression
            ):
                raise storage.ReadError("not_available")
            project = frozenset(
                f for f in project if not contributes(f) or f in source.disclose
            )
            expression = frozenset(
                f for f in expression if not contributes(f) or f in source.disclose
            )
            filters = tuple(
                c
                for c in filters
                if not contributes(c.path) or any(f.accepts(c) for f in source.filters)
            )
            masks = frozenset(
                m
                for m in masks
                if not contributes(m.path)
                or source.recipient == p.recipient
                and m in source.masks
            )
            count = count and source.recipient == p.recipient and source.count
            expires = min(expires, grant.expires)
    except (Denied, storage.ReadError):
        masks, count = frozenset(), False
        project, expression, filters, expires = (
            frozenset(),
            frozenset(),
            (),
            decision.expires,
        )
    return (
        target,
        model,
        replace(
            decision,
            expires=expires,
            permissions=p.model_copy(
                update={
                    "project": project,
                    "expression": expression,
                    "filters": filters,
                    "masks": masks,
                    "count": count,
                }
            ),
        ),
    )


def resolve(
    tx,
    ctx: RequestContext,
    target: ManagedTarget,
    plan,
    recipient,
    limit,
    *,
    match_keys=(),
    controls=NO_CONTROLS,
    identified=None,
    trail=(),
):
    selection = identified or identify(tx, ctx, target)
    model, groups, _, parents = selection
    use = Use(
        "project",
        Target(kind=target.kind, ref=target.ref),
        expand(model, plan.projections),
        plan.predicate,
        recipient,
        expand(model, plan.expressions),
        match_keys=expand(model, match_keys),
        controls=controls,
        content_positions=_content_positions(groups),
    )
    decision = decide_use(tx, ctx, use, ancestors=parents)
    if not groups:
        raise storage.ReadError("selection_conflict")
    if (
        isinstance(target, Current)
        and target.selections is not None
        and target.selections != _anchors(groups)
    ):
        raise storage.ReadError("selection_conflict")
    if len(_anchors(groups)) > 1 and (model.descriptor.key or model.descriptor.ordered):
        raise storage.ReadError("insufficient_evidence")
    return resolve_fixed(tx, ctx, plan, limit, selection, decision, use, trail=trail)


def resolve_fixed(
    tx, ctx, plan, limit, selection, decision, use, *, trail=(), publication=None
):
    model, groups, _, _ = selection
    p = decision.permissions
    proof, selected, positions, items, writers = processing(
        tx, ctx, selection, decision, use, trail=trail, publication=publication
    )
    slices = []
    paths = []
    for index, part, _ in selected:
        group = groups[index]
        if isinstance(part, storage.ComputedPart):
            slices.append(part)
            continue
        item = items[part.submission]
        binding, batch = item.binding, item.batch
        internal = list(p.internal)
        contributors = []
        for src in part.sources:
            grant = proof.grants[src.submission]
            auth = grant.permissions
            if src.fields is not None and any(
                c.path not in src.fields for c in auth.internal
            ):
                raise Denied(
                    use, "unproven_condition", grant.grant_id, visible=proof.visible
                )
            internal.extend(auth.internal)
            contributors.append(
                replace(
                    src,
                    fields=frozenset(src.paths(grant.dependencies)),
                    others=(),
                    group=index,
                )
            )
            paths.append(
                {
                    "content": str(group.content),
                    "role": src.role,
                    "ordinal": src.ordinal,
                    "grant": str(grant.grant_id),
                }
            )
        auth = proof.grants[item.id].permissions
        scope = storage.ReadScope(
            frozenset(use.fields),
            frozenset(part.positions),
            p.allow_partial
            and all(
                proof.grants[src.submission].permissions.allow_partial
                for src in part.sources
            ),
            auth.max_members or limit,
            tuple(internal),
            plan.predicate,
            expressions=use.operands,
        )
        piece = storage.resolve_slice(
            submission=item.id,
            source=binding.source,
            binding_revision=binding.revision,
            model=writers[binding.contract],
            received=batch.received,
            valid=batch.valid,
            coverage=part.coverage or batch.coverage,
            missing=batch.missing,
            excess=batch.excess,
            scope=scope,
            max_members=limit,
            selected=part.positions,
        )
        slices.append(replace(piece, group=index, contributors=tuple(contributors)))
    fixed = storage.compose_slice(
        tuple(slices),
        target=model,
        ordered=model.descriptor.ordered,
        max_members=min(limit, p.max_members or limit),
        content=groups[0].content if len(groups) == 1 else None,
    )
    ref = audit(
        tx,
        ctx,
        use,
        "allowed",
        decision.grant_id,
        dependencies=sorted(decision.dependencies),
        predicate=decision.predicate_index(use),
        sources=paths,
        **(
            {
                "membership": {
                    str(k): str(proof.grants[k].grant_id) for k in proof.membership
                }
            }
            if proof.membership
            else {}
        ),
        processor=proof.principal.identity.subject,
    )
    return replace(
        fixed,
        positions=tuple(positions) if p.positions else fixed.positions,
        decision_ref=ref,
        selections=groups,
    ), Projection(ref, decision, use, proof)
