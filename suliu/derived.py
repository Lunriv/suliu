"""将已确定的计算输出编入数据集，独立记录采用决定、原输出和物理表示。"""

from dataclasses import asdict, dataclass, replace
from uuid import UUID

from psycopg.types.json import Jsonb

from . import datasets, ingestion, storage
from .computation.plan import CalculationError
from .computation.postgres import observe_values
from .computation.request import AdoptionTarget, Evaluation
from .context import Identity
from .governance.policy import Target, Use
from .governance.quality import Change, assess_quality, record_approval, record_judgment
from .governance.records import (
    Denied,
    audit,
    authorized_transaction,
    decide_use,
    recheck,
)
from .handoffs import Permit
from .model.comparison import Operation, assess_contract
from .model.registry import admit_new_use, check_new_use, resolve_model
from .model.validation import validate_shape
from .storage import ReadError


def model_fit(writer, reader):
    (result,) = assess_contract(writer, reader, (Operation(),))
    if result.status not in ("satisfied", "conditional"):
        raise ReadError("incompatible_input")
    if reader.ordered and not writer.ordered:
        raise ReadError("order_unproven")


def require_conformity(value, model, rules):
    model_fit(value.descriptor, model.descriptor)
    if value.descriptor.coverage != "complete" and not rules.allow_partial:
        raise ReadError("incomplete_input")
    shape = validate_shape(model.descriptor, value.members)
    if shape.conflicts or shape.unknown:
        raise ReadError("incompatible_input")


def assess(tx, ctx, descriptor, members, coverage, rule, now):
    plan = assess_quality(None, rule, descriptor, [Change(None) for _ in members], now)
    marks = (
        observe_values(tx, descriptor, members, rule.predicate, rule.eligibility)
        if members
        else []
    )
    return plan.finish(marks, complete=coverage == "complete")


def destination(tx, ctx, target, *, action="adopt", lock=True):
    dataset = storage.dataset(tx, ingestion.domain_of(ctx), target.dataset, change=lock)
    dest = _resolve_destination(
        tx, ctx, target, dataset, storage.heads(tx, dataset.id), action
    )
    _, _, _, model, _, use, authority = dest
    admit_new_use(tx, "adoption", model.revision)
    recheck(tx, ctx, use, authority, (model.revision, model.definition_id))
    return dest


def preview_destinations(tx, ctx, call):
    """预览同一快照下的目标与结构。逐端核权，不抢占写入资格或预判成员质量。"""
    datasets_by_id = {}
    heads = {}
    revisions = set()
    for take in call.request.outputs:
        target = take.adopt
        ref = target.dataset
        if ref not in datasets_by_id:
            datasets_by_id[ref] = (
                storage.dataset(tx, ingestion.domain_of(ctx), ref),
                storage.heads(tx, ref),
            )
        _, _, head, model, *_ = _resolve_destination(
            tx, ctx, target, *datasets_by_id[ref], "adopt"
        )
        export = call.bound.route.exports[take.key]
        model_fit(call.bound.steps[export.source].descriptor, model.descriptor)
        heads[take.key] = head
        revisions.add(model.revision)
    check_new_use(tx, "adoption", list(revisions))
    return heads


def _resolve_destination(tx, ctx, target, dataset, heads, action):
    scope = target.scope_key or ""
    current = heads.get(scope)
    model = resolve_model(
        tx,
        ingestion.domain_of(ctx),
        revision=current.model if current else dataset.model_revision,
    )
    rules = datasets.Requirements.model_validate(dataset.rules)
    use = Use(
        action,
        Target(kind="dataset", ref=dataset.id),
        fields=datasets._leaves(model),
        assess=rules.requires("adoption"),
        approve=target.approval == "inline",
    )
    parents = (model.revision, model.definition_id)
    authority = decide_use(tx, ctx, use, ancestors=parents)
    if scope not in (dataset.partitions or ("",)):
        raise ReadError("scope_conflict")
    if target.requirement != dataset.requirement:
        raise ReadError("requirement_conflict")
    if target.previous != (current.selection if current else None):
        raise ReadError("selection_conflict")
    return dataset, scope, current, model, rules, use, authority


def inspect_adoption(
    tx,
    ctx,
    ref,
    requirement,
    *,
    scope=None,
    previous=None,
    output=None,
    revision=None,
    result_ref=None,
    request_ref=None,
):
    """同一目标分区的一项前态只有一个直接后继。回查当次决定，不追随新头部。"""
    dataset = storage.dataset(tx, ingestion.domain_of(ctx), ref)
    use = Use("adopt", Target(kind="dataset", ref=dataset.id))
    decide_use(tx, ctx, use)
    row = tx.execute(
        """SELECT a.id,a.revision_id,a.decision_id,a.effective_at,d.request_ref,
                  p.output_key,p.calculation_id,(p.evidence->>'adoptedResult')::uuid
           FROM storage.adoption a
           JOIN governance.audit d ON d.id=a.decision_id
           JOIN computation.production p ON p.content_id=a.revision_id AND p.decision_id=a.decision_id
           WHERE a.dataset_id=%s AND a.scope_key=%s AND a.previous_id IS NOT DISTINCT FROM %s::uuid
             AND a.requirement_id=%s AND d.identity_context=%s AND d.domain_key=%s AND d.purpose=%s""",
        (
            dataset.id,
            scope or "",
            previous,
            requirement,
            Jsonb(asdict(ctx.identity)),
            ctx.domain,
            ctx.purpose,
        ),
    ).fetchone()
    if row:
        selection, content, decision, at, request, key, calculation, result = row
        if all(
            expected is None or expected == actual
            for expected, actual in (
                (output, key),
                (revision, calculation),
                (result_ref, result),
                (request_ref, request),
            )
        ):
            return {
                "dataset": ref,
                "scopeKey": scope,
                "requirement": requirement,
                "previous": previous,
                "content": content,
                "selection": selection,
                "adoptedAt": at,
                "decision": decision,
                "requestRef": request,
                "output": key,
                "revision": calculation,
                "resultRef": result,
            }
    raise ReadError("not_found")


def _virtual_requirements(rules, purpose):
    if rules.independent or rules.retain_until:
        raise ReadError("independent_copy_required")
    if rules.requires("adoption"):
        rule = datasets._adoption_rule(rules, purpose)
        if rule.require_approval:
            raise ReadError("approval_required")
        return rule


def _virtual_call(tx, ctx, evaluation, model, trail, *, replay=False):
    from .evaluations import prepare

    call = prepare(tx, tx.database, ctx, evaluation, trail=trail, replay=replay)
    key = evaluation.outputs[0].key
    export = call.bound.route.exports[key]
    model_fit(call.bound.steps[export.source].descriptor, model.descriptor)
    return call


def register_virtual(db, ctx, target, evaluation, confirm):
    """选择生效的规则。只验证约束与依赖，不读取成员、生成产物或预判质量。"""
    if not evaluation.revision or len(evaluation.outputs) != 1:
        raise ReadError("virtual_output_required")
    port = evaluation.outputs[0]
    if (
        port.mode != "inline"
        or port.reuse
        or port.fields
        or port.limit is not None
        or evaluation.independent
    ):
        raise ReadError("virtual_output_required")
    with authorized_transaction(db, ctx) as tx:
        dataset, scope, head, model, rules, use, authority = destination(
            tx, ctx, target, action="register_virtual"
        )
        _virtual_requirements(rules, ctx.purpose)
        call = _virtual_call(tx, ctx, evaluation, model, ((dataset.id, scope),))
        call.review(tx, coordinate=True)
        number = head.number + 1 if head else 1
        content = storage.record_version(
            tx,
            dataset,
            scope,
            head.content if head else None,
            model.revision,
            "unknown",
            None,
            virtual=evaluation,
        )
        decision = audit(
            tx,
            ctx,
            use,
            "allowed",
            authority.grant_id,
            content=str(content),
            revision=str(evaluation.revision),
            output=port.key,
        )
        selection, at = storage.select_revision(
            tx, dataset, scope, target.previous, number, content, decision, None
        )
        return confirm(
            {
                "dataset": dataset.id,
                "requirement": dataset.requirement,
                "selection": selection,
                "content": content,
                "adoptedAt": at,
                "decision": decision,
            }
        )


def adopt_output(tx, db, ctx, run, key, target):
    from .materializations import record

    dest = destination(tx, ctx, target)
    if key in run.reused:
        return _adopt_saved(
            tx, ctx, dest, target, run.read[run.reused[key]], "evaluation"
        )
    value = run.execution.outputs[key]
    run.call.for_review((key,)).review(tx, coordinate=True)

    def link(content, decision):
        record(tx, run, key, decision, content=content)

    return _select(tx, ctx, dest, target, value, key, link)


def adopt_reference(tx, db, ctx, ref, request):
    from .materializations import complete_result

    target = AdoptionTarget(
        dataset=ref,
        scope_key=request.scope_key,
        previous=request.expected_selection,
        requirement=request.requirement,
        approval=request.approval,
    )
    dest = destination(tx, ctx, target)
    if request.model_revision != dest[3].revision:
        raise ReadError("requirement_conflict")
    view = complete_result(tx, ctx, request.result_ref)
    actual = view.entered(view.read(tx, db.settings.max_members))
    receipt = _adopt_saved(tx, ctx, dest, target, actual, request.basis)
    return datasets.AdoptResult(
        dataset=ref,
        requirement=request.requirement,
        member_count=view.saved.count,
        coverage=view.saved.descriptor.coverage,
        **receipt,
    )


def _adopt_saved(tx, ctx, dest, target, actual, basis):
    from .computation.engine import Output
    from .computation.production import record

    view = actual.opened
    saved = view.saved
    view.review(tx, coordinate=True)
    value = Output(saved.descriptor, actual.members, saved.shape, saved.evidence)

    def link(content, decision):
        evidence = {
            "adoptedResult": str(saved.ref),
            "grant": str(view.prior.decision.grant_id),
            "engine": "retained",
            "steps": [],
            "exclusive": saved.evidence["exclusive"],
            "changes": saved.evidence["changes"],
            "visible": saved.evidence["visible"],
        }
        record(
            tx,
            decision,
            saved.binding,
            saved.key,
            evidence,
            actual.parts,
            content=content,
        )

    return _select(
        tx, ctx, dest, target, value, saved.key, link, source=view, basis=basis
    )


def _select(
    tx, ctx, dest, target, value, key, link, *, source=None, basis="evaluation"
):
    dataset, scope, current, model, rules, use, authority = dest
    require_conformity(value, model, rules)
    now = datasets._decision_time(tx, authority, {})
    check = datasets._adoption_rule(rules, ctx.purpose) if use.assess else None
    if check:
        assessment = assess(
            tx,
            ctx,
            model.descriptor,
            value.members,
            value.descriptor.coverage,
            check,
            now,
        )
        verdict = assessment.verdict(check, ctx.purpose, now)
        if verdict != "passed":
            raise ReadError(verdict)
        if check.require_approval and not target.approval:
            raise ReadError("approval_required")
    if target.approval and not (check and check.require_approval):
        raise ReadError("judgment_inapplicable")
    previous = current.content if current else None
    number = current.number + 1 if current else 1
    content = storage.record_version(
        tx,
        dataset,
        scope,
        previous,
        model.revision,
        value.descriptor.coverage,
        len(value.members),
    )
    decision = audit(
        tx,
        ctx,
        use,
        "allowed",
        authority.grant_id,
        content=str(content),
        output=key,
        basis=basis,
    )
    link(content, decision)
    until = rules.retain_until or authority.expires
    shared = {}
    if source:
        if rules.retain_until and rules.retain_until > source.saved.expires:
            raise ReadError("independent_copy_required")
        until = min(until, source.saved.expires)
        if not rules.independent:
            shared = {
                i: source.fixed.representation.at(i) for i in source.fixed.positions
            }
    if until <= now:
        raise ReadError("independent_copy_required")
    prepared = storage.prepare_representation(
        tx,
        content=content,
        members={} if shared else dict(enumerate(value.members)),
        shared=shared,
        decision=decision,
        until=until,
    )
    storage.activate_representation(tx, prepared)
    judgment = approval = None
    if check:
        judgment = record_judgment(
            tx, content, dataset.requirement, decision, assessment, check, [], verdict
        )
        if target.approval:
            approval = record_approval(
                tx, content, dataset.requirement, decision, check.stage, judgment
            )
    selection, at = storage.select_revision(
        tx, dataset, scope, target.previous, number, content, decision, judgment
    )
    return {
        "content": content,
        "selection": selection,
        "judgment": judgment,
        "approval": approval,
        "adoptedAt": at,
        "decision": decision,
    }


@dataclass(frozen=True)
class Production:
    content: UUID
    coverage: str
    size: int | None
    invocation: object
    key: str
    proof: dict
    producer: object = None
    rules: datasets.Requirements | None = None
    publication: object = None
    adoption: Permit | None = None

    def review(self, tx, *, coordinate):
        try:
            if self.adoption:
                self.adoption.review(tx)
            self.invocation.review(tx, coordinate=coordinate)
        except CalculationError as exc:
            raise Denied(
                Use("project", Target(kind="content", ref=self.content)), str(exc)
            ) from None

    def evaluate(self, tx, model, *, budget):
        from .evaluations import run

        actual = run(tx, tx.database, self.invocation, self.producer, budget=budget)
        value = actual.execution.outputs[self.key]
        require_conformity(value, model, self.rules)
        evidence = actual.proof(self.key)
        evidence.update(
            binding=actual.call.fixed(self.key).model_dump(mode="json"),
            inputs=[p for _, p in actual.actual(self.key)],
            output=self.key,
            count=len(value.members),
            coverage=value.descriptor.coverage,
        )
        admission = _virtual_requirements(self.rules, self.producer.purpose)
        checks = [(admission, self.producer.purpose)] if admission else []
        if self.publication:
            checks.append(self.publication)
        for rule, purpose in checks:
            now = tx.execute("SELECT statement_timestamp()").fetchone()[0]
            assessment = assess(
                tx,
                self.producer,
                model.descriptor,
                value.members,
                value.descriptor.coverage,
                rule,
                now,
            )
            verdict = assessment.verdict(rule, purpose, now)
            if verdict != "passed":
                raise ReadError(verdict)
            evidence.setdefault("quality", []).append(
                {"rule": rule.model_dump(mode="json"), "verdict": verdict}
            )
        return value, evidence


def _virtual(tx, ctx, content, model, trail, publication):
    row = tx.execute(
        """SELECT r.virtual_binding,a.identity_context,a.purpose,a.domain_key,q.rules,q.id
           FROM storage.revision r JOIN storage.adoption s ON s.revision_id=r.id AND s.number=(
              SELECT min(number) FROM storage.adoption WHERE revision_id=r.id)
           JOIN governance.audit a ON a.id=s.decision_id
           JOIN storage.requirement q ON q.dataset_id=s.dataset_id
           WHERE r.id=%s AND r.virtual_binding IS NOT NULL ORDER BY q.number DESC LIMIT 1""",
        (content,),
    ).fetchone()
    if not row:
        raise ReadError("representation_unavailable")
    binding, identity, purpose, domain, rules, requirement = row
    prior = ctx.virtual_input(content)
    producer = replace(
        ctx, identity=Identity(**identity), purpose=purpose, domain=domain
    )
    if prior:
        producer = producer.with_inputs(prior["inputs"])
    inputs = Evaluation.model_validate(prior["binding"] if prior else binding)
    rules = datasets.Requirements.model_validate(rules)
    _virtual_requirements(rules, purpose)
    release_check = None
    if publication:
        if publication != requirement:
            raise ReadError("requirement_conflict")
        if rules.requires("publication"):
            rule = rules.rule_for("publication", ctx.purpose)
            if not rule or rule.require_approval:
                raise ReadError("rule_inapplicable")
            release_check = (rule, ctx.purpose)
    call = _virtual_call(tx, producer, inputs, model, trail, replay=bool(prior))
    key = inputs.outputs[0].key
    export = call.bound.route.exports[key]
    coverage = call.bound.steps[export.source].descriptor.coverage
    proof = {
        "exclusive": [
            r.model_dump(mode="json") for r in call.definition.exclusives[key]
        ]
    }
    return Production(
        content, coverage, None, call, key, proof, producer, rules, release_check
    )


def material(
    tx, ctx, content, *, model=None, virtual=False, trail=(), publication=None
):
    """已采用计算版在原生产者上下文复核，调用者仍须有数据集或该内容的独立许可。"""
    from .materializations import adoption_basis, original_inputs

    if content in trail or len(trail) >= tx.settings.max_calculation_steps:
        raise ReadError("cyclic_reference")
    if virtual:
        return _virtual(tx, ctx, content, model, (*trail, content), publication)
    row = tx.execute(
        """SELECT r.coverage,r.member_count,p.output_key,p.binding,p.evidence,
           a.identity_context,a.purpose,a.domain_key
           FROM storage.revision r JOIN computation.production p ON p.content_id=r.id
           JOIN governance.audit a ON a.id=p.decision_id WHERE r.id=%s""",
        (content,),
    ).fetchone()
    if not row:
        raise ReadError("representation_unavailable")
    coverage, count, key, binding, evidence, identity, purpose, domain = row
    producer = replace(
        ctx, identity=Identity(**identity), purpose=purpose, domain=domain
    )
    permit = None
    if used := evidence.get("adoptedResult"):
        origin, permit = adoption_basis(
            tx, producer, UUID(used), evidence["grant"], (*trail, content)
        )
    else:
        origin = original_inputs(
            tx,
            tx.database,
            producer,
            Evaluation.model_validate(binding),
            evidence,
            (*trail, content),
        )
    return Production(content, coverage, count, origin, key, evidence, adoption=permit)


def fixed_content(tx, ctx, content, model, rules, limit):
    """重核、切回和发布读取同一个派生版，沿原生产输入复核许可。"""
    produced = material(tx, ctx, content)
    produced.review(tx, coordinate=True)
    if produced.coverage != "complete" and not rules.allow_partial:
        raise ReadError("incomplete_input")
    if produced.size > limit:
        raise ReadError("input_limit")
    scope = storage.ReadScope(
        frozenset(datasets._leaves(model)), None, rules.allow_partial, limit
    )
    part = storage.ComputedPart(
        model, tuple(range(produced.size)), produced.coverage, scope, 0
    )
    return storage.compose_slice(
        (part,),
        target=model,
        ordered=model.descriptor.ordered,
        content=content,
        max_members=limit,
    )
