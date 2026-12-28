"""管理计算结果的留存、复用和领取。存储层保存正文，各输出分别核验。"""

from dataclasses import dataclass, replace
from uuid import uuid4

from . import handoffs, ingestion, storage
from .access import Disclosure, Projection
from .computation import production
from .computation.engine import Output
from .computation.grouping import components
from .computation.planning import layout
from .computation.production import Saved, check_available
from .computation.refs import InputRef, LogicError
from .computation.request import Binding, ResultRef, Take
from .derived import adopt_output
from .evaluation_inputs import Consumed, Demand, Opened
from .governance.policy import Controls, Target, Use
from .governance.records import (
    Denied,
    audit,
    audit_disclosure,
    authorized_transaction,
    decide_use,
    recheck,
    retained_access,
)
from .model.registry import ensure_domain
from .service import calculated, delivery
from .service.calculated import fields_of


def _use(ref, action):
    return Use(action, Target(kind="result", ref=ref))


def _provenance(call, key):
    """保存决定的标识和角色关系，不复制权限正文。"""
    result = []
    for slot in call.definition.route.for_output(key):
        prior = call.opened[slot].prior
        nested = (
            {
                str(p.content): _provenance(p.invocation, p.key)
                for p in prior.processing.computed
                if p.size is None
            }
            if prior.processing
            else {}
        )
        result.append(
            {
                "slot": slot.model_dump(),
                "grant": str(prior.decision.grant_id),
                "processing": sorted(
                    str(p.grant_id) for p in prior.processing.grants.values()
                )
                if prior.processing
                else [],
                **({"virtual": nested} if nested else {}),
            }
        )
    # 固定定义的调用许可也限定端和互斥披露范围。即使没有数据实参，换权后也不能沿用旧规则。
    return {
        "definition": sorted(
            str(p.decision.grant_id) for p in call.for_review((key,)).definition.permits
        ),
        "inputs": result,
    }


def record(tx, run, key, decision, *, result=None, content=None):
    call = run.call
    request = call.fixed(key)
    proof = run.proof(key)
    proof["grants"] = _provenance(call, key)
    proof["visible"] = run.visible(key)
    proof["count"] = run.can_count(key)
    segments = [p for _, p in run.actual(key)]
    if pinned := call.virtual_inputs(key):
        proof["virtualInputs"] = pinned
    return production.record(
        tx,
        decision,
        request,
        key,
        proof,
        segments,
        result=result,
        content=content,
        combinations=[link.decision for link in call.links_for(key) if link.decision],
    )


def retain(tx, db, ctx, run, key, expires, *, adopt=None):
    permit = handoffs.approval(tx, ctx, "retain")
    if not adopt:
        run.call.for_review((key,)).review(tx, coordinate=True)
    permit.review(tx)
    domain = ingestion.domain_of(ctx)
    decision = audit(
        tx,
        ctx,
        permit.use,
        "allowed",
        permit.decision.grant_id,
        output=key,
        expires=expires.isoformat(),
    )
    ensure_domain(tx, domain, str(decision))
    output = run.execution.outputs[key]
    ref = production.reserve(tx, domain, output, expires)
    prepared = storage.prepare_representation(
        tx,
        result=ref,
        members=dict(enumerate(output.members)),
        shared={},
        decision=decision,
        until=expires,
    )
    storage.activate_representation(tx, prepared)
    record(tx, run, key, decision, result=ref)
    if adopt:
        issued = adopt_output(tx, db, ctx, run, key, adopt)
        tx.execute(
            "UPDATE computation.result SET selection_ref=%s WHERE ref=%s",
            (issued["selection"], ref),
        )
    return ref


def save(tx, db, ctx, run, take):
    if take.mode == "reference":
        ref = retain(tx, db, ctx, run, take.key, take.expires_at)
        return {"resultRef": ref, "expiresAt": take.expires_at}
    return adopt_output(tx, db, ctx, run, take.key, take.adopt)


def _authority(tx, ctx, saved, use):
    # 新消费者必须有明确产物权限；原持有者只能在原用途和原留存资格下直接领取。
    if not saved.owner(ctx):
        return decide_use(tx, ctx, use)
    grant = decide_use(tx, ctx, Use("retain", Target(kind="domain")))
    if grant.grant_id != saved.authorization:
        raise Denied(use, "approval_changed", saved.authorization)
    return retained_access(
        tx,
        ctx,
        use,
        grant,
        fields_of(saved.descriptor),
        visible=saved.evidence["visible"],
        count=saved.evidence["count"],
    )


def original_inputs(tx, db, ctx, binding, evidence, trail):
    """当前权限下验证固定的生产依据。只做切面定位，永不重读原始成员。"""
    from . import evaluations
    from .computation.request import Horizon

    # 依各自原选择定位，不用最晚获知时间替代多个角色的不同前态。
    request = binding.model_copy(update={"consistency": Horizon()})
    ctx = ctx.with_inputs(evidence.get("virtualInputs"))
    call = evaluations.prepare(tx, db, ctx, request, trail=trail, replay=True)
    if _provenance(call, request.outputs[0].key) != evidence["grants"]:
        raise Denied(Use("retain", Target(kind="domain")), "approval_changed")
    _confirm_combinations(call, request.outputs[0].key, evidence)
    return call


def _confirm_combinations(call, key, evidence):
    links = call.links_for(key)
    if len(links) != len(evidence["combinations"]):
        raise LogicError("reuse_mismatch", (key,))
    for link, proof in zip(links, evidence["combinations"], strict=True):
        if link.basis()["grants"] != proof["grants"]:
            raise Denied(Use("retain", Target(kind="domain")), "approval_changed")
        if link.identities:
            link.identities.restore(proof["sourceFacts"])
        for a, b, state in proof["identity"] or ():
            link.identities.consulted[a, b] = tuple(state) if state else None
            if link.identities.snapshot.get((a, b)) != link.identities.consulted[a, b]:
                raise Denied(Use("retain", Target(kind="domain")), "identity_changed")


def verify_origin(tx, db, ctx, saved, trail=()):
    saved.available()
    return _producer_inputs(tx, db, ctx, saved, trail)


def _producer_inputs(tx, db, ctx, saved, trail):
    if saved.ref in trail or len(trail) >= db.settings.max_calculation_steps:
        raise LogicError("cyclic_reference", ("resultRef",))
    producer = replace(ctx, identity=saved.identity, purpose=saved.purpose)
    if not saved.owner(ctx):
        origin = decide_use(tx, producer, Use("retain", Target(kind="domain")))
        if origin.grant_id != saved.authorization:
            raise Denied(_use(saved.ref, "project"), "approval_changed")
    try:
        return original_inputs(
            tx, db, producer, saved.binding, saved.evidence, (*trail, saved.ref)
        )
    except Denied as e:
        e.context = e.context or producer
        raise


def adoption_basis(tx, ctx, ref, grant, trail):
    """已采用版有自己的表示和期限。关闭原领取入口不撤销目标的采用，当前禁令仍沿原依据生效。"""
    saved = production.result(tx, ingestion.domain_of(ctx), ref)
    use = Use(
        "project",
        Target(kind="result", ref=ref),
        fields=tuple(sorted(fields_of(saved.descriptor))),
        recipient=ctx.identity.response_recipient,
        input_positions=tuple(range(saved.count)),
    )
    decision = _authority(tx, ctx, saved, use)
    if str(decision.grant_id) != grant:
        raise Denied(use, "approval_changed")
    return _producer_inputs(tx, tx.database, ctx, saved, trail), handoffs.Permit(
        ctx, use, decision
    )


def accessible(tx, db, ctx, ref):
    saved = production.result(tx, ingestion.domain_of(ctx), ref)
    _authority(tx, ctx, saved, _use(ref, "verify_result"))
    verify_origin(tx, db, ctx, saved)
    return saved


def _result_scope(descriptor, permissions):
    """产物覆盖描述相对于原产物。限位置或有隐藏条件的接收方只能说明获准范围。"""
    if permissions.positions is not None or permissions.internal:
        return descriptor.model_copy(update={"coverage": "partial"})
    return descriptor


def identify_result(tx, ctx, ref):
    """同一事务后续仍需按投影核权并核实生产链，定位本身不准许领取。"""
    saved = production.result(tx, ingestion.domain_of(ctx), ref)
    authority = _authority(tx, ctx, saved, _use(ref, "discover"))
    return saved, authority.permissions


def discover(tx, db, ctx, ref):
    from .service.description import published

    saved, p = identify_result(tx, ctx, ref)
    verify_origin(tx, db, ctx, saved)
    # 先按原产物的覆盖与数量核对读取范围，再向接收方说明其获准切面。
    if p.recipient == ctx.identity.response_recipient:
        scope = storage.ReadScope(
            p.read, p.positions, p.allow_partial, p.max_members or saved.count
        )
        try:
            scope.admitted_positions(
                saved.descriptor.coverage, range(saved.count), db.settings.max_members
            )
        except storage.ReadError:
            p = p.model_copy(
                update={
                    "project": frozenset(),
                    "expression": frozenset(),
                    "masks": frozenset(),
                    "filters": (),
                    "count": False,
                }
            )
    descriptor = _result_scope(
        published(saved.descriptor, p.describe).model_copy(
            update={"coverage": saved.descriptor.coverage}
        ),
        p,
    )
    full = fields_of(saved.descriptor)
    complete = (
        not p.internal
        and p.positions is None
        and full <= p.describe & p.project
        and (not p.max_members or p.max_members >= saved.count)
    )
    # 路径可否整体投影、度量是否为键，只能按未裁剪的模型判断。
    return descriptor, p, saved.shape, complete, saved.descriptor


def check_history(tx, ctx, ref):
    saved = production.result(tx, ingestion.domain_of(ctx), ref)
    use = _use(ref, "verify_delivery")
    permission = _authority(tx, ctx, saved, use)
    audit(tx, ctx, use, "allowed", permission.grant_id)


def describe(tx, db, ctx, ref):
    saved = production.result(tx, ingestion.domain_of(ctx), ref)
    authority = _authority(tx, ctx, saved, _use(ref, "verify_result"))
    if saved.state == "available":
        verify_origin(tx, db, ctx, saved)
    p = authority.permissions
    shown = p.describe
    from .service.description import published

    descriptor = _result_scope(
        published(saved.descriptor, shown).model_copy(
            update={"coverage": saved.descriptor.coverage}
        ),
        p,
    )
    changes = saved.evidence["changes"]
    if (
        not fields_of(saved.descriptor) <= shown
        or p.internal
        or p.positions is not None
    ):
        changes = {"form": "snapshot", "appendOnly": False}
    counts = (
        p.count
        and not (p.internal or p.positions is not None or saved.evidence["exclusive"])
        and (p.max_members is None or p.max_members >= saved.count)
    )
    return {
        "resultRef": saved.ref,
        "key": saved.key,
        "mode": "reference",
        "state": saved.state,
        "descriptor": descriptor,
        "shape": saved.shape,
        "expiresAt": saved.expires,
        "coverage": descriptor.coverage,
        "members": saved.count if counts else None,
        "changes": changes,
        "truncated": False,
    }


def close(tx, db, ctx, ref, basis):
    saved = production.result(tx, ingestion.domain_of(ctx), ref)
    use = _use(ref, "manage_result")
    decision = _authority(tx, ctx, saved, use)
    cause = audit(tx, ctx, use, "allowed", decision.grant_id, basis=basis)
    if not tx.execute(
        """UPDATE computation.result SET closed_by=%s WHERE ref=%s AND closed_by IS NULL
                      RETURNING ref""",
        (cause, ref),
    ).fetchone():
        raise LogicError("result_unavailable", ("resultRef",))
    tx.execute(
        "UPDATE storage.representation SET active=false WHERE result_id=%s AND active",
        (ref,),
    )
    return {"resultRef": ref, "state": "closed"}


@dataclass(frozen=True)
class ResultInput(Opened):
    saved: Saved
    origin: object

    def review(self, tx, *, coordinate):
        check_available(tx, (self.saved.ref,))
        self.origin.review(tx, coordinate=coordinate)
        recheck(tx, self.ctx, self.prior.use, self.prior.decision, ())

    def entered(self, read):
        part = {
            "role_key": self.item.source.role,
            "ordinal": self.item.source.ordinal,
            "result_id": str(self.saved.ref),
            "read_decision": str(self.prior.ref),
            "input_scope": {
                "positions": self.fixed.positions,
                "coverage": self.fixed.coverage,
                "readPositions": read.positions,
                "domain": self.ctx.domain,
                "physical": {str(k): v for k, v in read.locations[0].items()},
            },
            "dependencies": sorted(self.prior.decision.dependencies),
        }
        rows = read.members if isinstance(read, storage.ReadResult) else []
        return Consumed(self, [part], rows, read.positions, None)

    def approve(self, tx, read):
        prior = self.prior
        use = replace(
            prior.use,
            action="disclose",
            input_positions=self.fixed.positions,
            positions=read.positions,
        )
        decision = recheck(tx, self.ctx, use, prior.decision, ())
        issued = audit_disclosure(tx, self.ctx, use, decision, prior.ref)
        return Disclosure(issued, decision, use, (), origin=self.origin)


def opened(
    tx, db, ctx, saved, item, need, recipient, trail, route=None, *, matching=None
):
    desc = saved.descriptor
    use = Use(
        "project",
        Target(kind="result", ref=saved.ref),
        recipient=recipient,
        fields=tuple(sorted(fields_of(desc, need.projections)))
        if need.projections
        else (),
        expressions=tuple(sorted(fields_of(desc, need.expressions)))
        if need.expressions
        else (),
        match_keys=need.keys,
        controls=need.controls,
    )
    decision = _authority(tx, ctx, saved, use)
    if matching is None:
        origin = verify_origin(tx, db, ctx, saved, trail)
    else:
        # 原式复用已经解析了当次所有实参。核对固定生产依据后直接沿这些决定复核。
        saved.available()
        call, key = matching
        _require_same_result(ctx, saved, call, key)
        origin = call.for_review((key,))
    p = decision.permissions
    ref = audit(
        tx,
        ctx,
        use,
        "allowed",
        decision.grant_id,
        dependencies=sorted(decision.dependencies),
    )
    scope = storage.ReadScope(
        frozenset(use.fields),
        p.positions,
        p.allow_partial,
        p.max_members or saved.count,
        p.internal,
        None,
        ref,
        use.operands,
    )
    positions = scope.admitted_positions(
        desc.coverage, tuple(range(saved.count)), db.settings.max_members
    )
    desc = _result_scope(desc, p)
    representation = storage.Representation(
        saved.carrier,
        {logical: i for i, logical in enumerate(saved.order)}
        if saved.order is not None
        else None,
    )
    fixed = storage.ProducedSlice(desc, positions, scope, representation)
    changes = saved.evidence["changes"]
    if route:
        mapping = layout(
            route,
            item.source,
            desc,
            item.aliases,
            revision=None,
            append_only=changes["appendOnly"],
            stable_key=bool(changes.get("key")),
        )
        original = origin.definition.route
        parent = original.steps[original.exports[saved.key].source].node
        if proven := components(parent):
            mapping = replace(
                mapping,
                components={
                    k: proven[p] for k, p in mapping.paths.items() if p in proven
                },
            )
    else:
        from .computation.planning import Layout

        mapping = Layout(
            desc,
            desc,
            (),
            {path: path for path in need.projections},
            frozenset(use.fields),
        )
    return ResultInput(
        ctx, item, need, mapping, fixed, Projection(ref, decision, use), saved, origin
    )


def complete_result(tx, ctx, ref, *, trail=()):
    saved = production.result(tx, ingestion.domain_of(ctx), ref)
    item = Binding(
        source=InputRef(role="result"), target=ResultRef(kind="result", ref=ref)
    )
    need = Demand(tuple((p,) for p in saved.descriptor.fields), (), (), Controls())
    view = opened(
        tx, tx.database, ctx, saved, item, need, ctx.identity.response_recipient, trail
    )
    if view.fixed.scope.internal or view.size != saved.count:
        raise Denied(
            view.prior.use, "incomplete_authority", view.prior.decision.grant_id
        )
    return view


def prepare_result(tx, db, ctx, route, item, need, recipient, trail):
    if item.revision:
        raise LogicError("result_has_no_model", ("revision",))
    saved = production.result(tx, ingestion.domain_of(ctx), item.target.ref)
    return opened(tx, db, ctx, saved, item, need, recipient, trail, route)


def _require_same_result(ctx, saved, call, key):
    from json import dumps

    def contract(request):
        return dumps(request.model_dump(mode="json"), sort_keys=True)

    if (
        not saved.owner(ctx)
        or saved.key != key
        or contract(saved.binding) != contract(call.fixed(key))
        or _provenance(call, key) != saved.evidence["grants"]
        or call.virtual_inputs(key) != saved.evidence.get("virtualInputs", {})
    ):
        raise LogicError("reuse_mismatch", (key, "reuse"))
    _confirm_combinations(call, key, saved.evidence)


def reuse(tx, db, ctx, call, key, slot, ref):
    """完整替代要求同一式、同一实参、同一授权。行列裁剪应显式以结果为新输入。"""
    saved = production.result(tx, ingestion.domain_of(ctx), ref)
    item = Binding(source=slot, target=ResultRef(kind="result", ref=ref))
    need = Demand(tuple((p,) for p in saved.descriptor.fields), (), (), Controls())
    view = opened(
        tx,
        db,
        ctx,
        saved,
        item,
        need,
        ctx.identity.response_recipient,
        (),
        matching=(call, key),
    )
    if view.fixed.scope.internal or view.size != saved.count:
        raise LogicError("reuse_mismatch", (key, "reuse"))
    return view


def collect(db, ctx, ref, fields, limit, render, *, journal=None):
    from .governance.policy import Exclusive

    with authorized_transaction(db, ctx) as tx:
        saved = production.result(tx, ingestion.domain_of(ctx), ref)
        slot = InputRef(role="result")
        item = Binding(source=slot, target=ResultRef(kind="result", ref=ref))
        selected = fields or tuple((k,) for k in saved.descriptor.fields)
        need = Demand(selected, (), (), Controls())
        fixed = opened(
            tx, db, ctx, saved, item, need, ctx.identity.response_recipient, ()
        )
        alternatives = handoffs.choose_alternatives(
            tx, ctx, (Exclusive.model_validate(r) for r in saved.evidence["exclusive"])
        )
        actual = fixed.entered(fixed.read(tx, db.settings.max_members))
        check = fixed.approve(tx, actual)
        changes = saved.evidence["changes"]
        if fixed.fixed.coverage != saved.descriptor.coverage:
            changes = {"form": "snapshot", "appendOnly": False}
        value = Output(
            fixed.fixed.descriptor, actual.members, saved.shape, {"changes": changes}
        )
        take = Take(key=saved.key, fields=fields, limit=limit)
        info = calculated.present(
            take,
            value,
            explain=check.visible.issuperset(fixed.layout.fields),
            reused=True,
        )
        ticket = uuid4()
        response = render({"outputs": [info], "failures": [], "deliveryRef": ticket})
        issued = handoffs.disclosure(tx, ctx, "result", [check.ref], key=saved.key)
        segments = actual.parts
        ports = [
            {
                "key": saved.key,
                "decision": str(issued),
                "supplied": calculated.offered(info),
                "sources": [handoffs.coordinates(segments[0], check.ref)],
            }
        ]
        delivery.prepare_outputs(
            tx,
            ticket,
            issued,
            ctx.identity.response_recipient,
            ctx.purpose,
            {"processing": "result"},
            calculated.summary(ports),
            segments,
            ports,
        )
        delivery.reserve_alternatives(tx, ticket, ctx.identity, alternatives)
        if journal:
            journal(tx, ticket)
        return response, ticket, handoffs.Dispatch(((ctx, check),), (), results=(ref,))
