"""U01 固定数据集要求，U02 采用及切回，U04 对确定内容版作质量判断。"""

from collections import defaultdict, deque
from dataclasses import dataclass, replace
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, StrictInt, model_validator

from . import ingestion, storage
from .access import origin
from .computation.postgres import observe, observe_values
from .context import RequestContext
from .database import Database, Session
from .governance.policy import Decision, Target, Use
from .governance.quality import (
    Change,
    Observation,
    QualityAssessment,
    QualityPolicy,
    QualitySummary,
    Stage,
    assess_quality,
    decision_basis,
    prior_evidence,
    record_approval,
    record_judgment,
)
from .governance.records import (
    Denied,
    audit,
    authorized_transaction,
    decide_processing,
    decide_use,
    recheck,
    require,
    restrictions,
)
from .model.comparison import Operation, assess_contract, predicate_operation
from .model.descriptor import Name, Spec, leaf_paths
from .model.registry import ResolvedModel, admit_new_use, resolve_inputs, resolve_model
from .storage import ReadError, SourcePart


class Requirements(QualityPolicy):
    allow_partial: StrictBool = False
    ordered_parts: StrictBool = False
    independent: StrictBool = Field(
        False, description="独立保存所选内容，须有各来源的 copyUntil 许可。"
    )
    retain_until: AwareDatetime | None = None


class DatasetReceipt(Spec):
    dataset: UUID
    requirement: UUID


QualityAction = Literal["assess_quality", "approve_quality"]


class JudgmentInput(Spec):
    content: UUID
    requirement: UUID
    stage: Stage
    action: QualityAction
    prior: UUID | None = Field(
        None, description="批准必须指定同版、同要求、同阶段和同用途的通过判断。"
    )
    basis: Name | None = None

    @model_validator(mode="after")
    def reference(self) -> Self:
        if self.action == "approve_quality":
            if not self.prior or not self.basis:
                raise ValueError("approval requires prior judgment and basis")
        elif self.prior:
            raise ValueError("assessment selects its own evidence")
        return self


class JudgmentResult(DatasetReceipt):
    content: UUID
    scope_key: Name | None
    member_count: int
    stage: Stage
    purpose: Name
    action: QualityAction
    judgment: UUID
    decision: UUID
    verdict: Literal[
        "passed",
        "quality_failed",
        "insufficient_evidence",
        "control_count_mismatch",
        "empty_not_allowed",
        "no_applicable_members",
    ]
    prior: UUID | None
    approval_required: bool
    unit: Literal["occurrence"] = "occurrence"
    coverage: Literal["complete", "unknown", "partial"]
    observation: Observation
    rates: dict[str, float] | None
    evidence: UUID
    evidence_until: AwareDatetime | None
    gaps: tuple[Literal["unknown", "unchecked", "undetermined", "unknown_total"], ...]
    inherited: int
    rechecked: int


def _adoption_rule(rules, purpose):
    check = rules.rule_for("adoption", purpose)
    if not check:
        raise ReadError("rule_inapplicable")
    return check


class Selection(Spec):
    role: Name
    ordinal: StrictInt = Field(ge=0, le=2147483647)
    submission: UUID
    positions: tuple[StrictInt, ...] | None = None


class ReaderRequirement(Spec):
    reader_revision: UUID
    operations: tuple[Operation, ...] = Field(default=(Operation(),), min_length=1)


class Migration(Spec):
    content: UUID
    readers: tuple[ReaderRequirement, ...] = Field(
        (),
        description="须继续支持的已签读方及其操作。逐项核目标写方到读方的静态承诺，未指定操作时核完整读取。",
    )


class Candidate(Spec):
    requirement: UUID
    model_revision: UUID
    expected_selection: UUID | None
    scope_key: Name | None = None
    basis: Name
    approval: UUID | Literal["inline"] | None = Field(
        None,
        description="仅规则要求时提供。切回可引用该固定版的批准。inline 以当前主体和 basis 在采用事务中明确批准，另需批准权。",
    )
    parts: tuple[Selection, ...] = ()
    content: UUID | None = None
    result_ref: UUID | None = Field(
        None, description="按原生产端完整采用仍可合法重读的产物。"
    )
    migration: Migration | None = Field(
        None,
        description="当前分区已采用的基版。按 modelRevision 迁至同定义的已签模型，必须固定 expectedSelection。",
    )
    correction: UUID | None = Field(
        None,
        description="变化提交引用。按 expectedSelection 所指基版重新核定差异。与 parts、content、migration 互斥。",
    )

    @model_validator(mode="after")
    def fixed_input(self) -> Self:
        if (
            sum(
                map(
                    bool,
                    (
                        self.parts,
                        self.content,
                        self.correction,
                        self.migration,
                        self.result_ref,
                    ),
                )
            )
            != 1
        ):
            raise ValueError(
                "choose parts, content, correction, migration or resultRef"
            )
        if isinstance(self.approval, UUID) and not self.content:
            raise ValueError("prior approval requires fixed content")
        if self.migration and not self.expected_selection:
            raise ValueError("migration requires a selection")
        if len({(p.role, p.ordinal) for p in self.parts}) != len(self.parts):
            raise ValueError("duplicate input")
        return self


class AdoptResult(DatasetReceipt):
    content: UUID
    selection: UUID
    adopted_at: AwareDatetime
    decision: UUID
    judgment: UUID | None
    approval: UUID | None = None
    quality: QualitySummary | None = None
    member_count: int
    pending_positions: tuple[int, ...] = ()
    coverage: Literal["complete", "unknown", "partial"]


def _leaves(model):
    return tuple(
        p
        for k, node in model.descriptor.fields.items()
        for p in leaf_paths(node.value, (k,))
    )


def _bind_rules(model, rules):
    if rules.ordered_parts and not model.descriptor.ordered:
        raise ReadError("order_unproven")
    if rules.quality:
        try:
            for rule in rules.checks:
                for condition in (rule.eligibility, rule.predicate):
                    if condition:
                        condition.bind(model.descriptor)
        except (KeyError, TypeError, ValueError):
            raise ReadError("invalid_predicate") from None


def _validate_rules(tx, ctx, models, rules, previous=None):
    for model in models:
        _bind_rules(model, rules)
    if rules.quality or previous and previous.quality:
        return UUID(require(tx, ctx, Use("issue_quality", Target(kind="domain"))))
    return None


def _source_parts(request, items):
    parts = []
    for part in request.parts:
        batch = items[part.submission].batch
        positions = batch.valid if part.positions is None else part.positions
        parts.append(SourcePart(part.role, part.ordinal, part.submission, positions))
    return tuple(parts)


def _compare(writer: ResolvedModel, reader: ResolvedModel, operations):
    if writer.definition_id != reader.definition_id:
        raise ReadError("incompatible_input")
    results = assess_contract(writer.descriptor, reader.descriptor, operations)
    if any(r.status not in ("satisfied", "conditional") for r in results):
        raise ReadError("incompatible_input")
    return results


def _migration_basis(tx, ctx, original, model, rules, readers, binding):
    operations = [Operation()]
    if rules.quality:
        operations.extend(
            predicate_operation(c.path, c.op)
            for rule in rules.checks
            for c in (rule.eligibility, rule.predicate)
            if c
        )
    results = _compare(original, model, tuple(dict.fromkeys(operations)))
    # 确定切面的键和覆盖可当场补证。面向后续写入的消费承诺只能用完整值域证明。
    for consumer in readers:
        ref = consumer.reader_revision
        require(tx, ctx, Use("compare", Target(kind="revision", ref=ref)))
        reader = resolve_model(tx, model.domain, revision=ref)
        if reader.contract_revision or any(
            r.status != "satisfied"
            for r in _compare(model, reader, consumer.operations)
        ):
            raise ReadError("incompatible_input")
    return {
        "fromModel": str(original.revision),
        "toModel": str(model.revision),
        "binding": binding,
        "conditions": [d.reason for r in results for d in r.differences],
        "readers": [r.model_dump(mode="json", by_alias=True) for r in readers],
    }


def _inputs(tx, domain, content, parts, *, adopting=True):
    if not parts:
        return {}, {}
    membership = storage.membership_sources(tx, [content]) if content else {}
    refs = {src.submission for part in parts for src in part.sources}
    items = ingestion.get_submissions(
        tx, domain, refs | membership.keys(), adopting=adopting
    )
    return items, membership


def _authorize_parts(
    tx, ctx, model, items, parts, target, assess, membership, *, incoming=None
):
    """从提交恢复绑定和解释。检查每个来源的实际使用范围，不能拼接两份许可。"""
    if not parts:
        return {}, {}
    models = resolve_inputs(
        tx, model, {item.binding.contract for item in items.values()}
    )
    requested = {ref: [] for ref in items}
    for part in parts:
        for src in part.sources:
            requested[src.submission].append(src)
    uses = []
    for ref, item in items.items():
        writer = models[item.binding.contract]
        correction = (
            item.change.action
            if item.change and (incoming is None or ref == incoming)
            else None
        )
        leaves = _leaves(writer)
        if correction == "patch" and ref == incoming:
            leaves = tuple(
                leaf
                for path in item.patch_paths
                for leaf in leaf_paths(writer.descriptor.field(path).value, path)
            )
        positions, fields, field_positions = storage.source_scope(
            requested[ref], leaves, membership.get(ref)
        )
        use = Use(
            "process",
            Target(kind="submission", ref=ref),
            fields,
            field_positions=field_positions,
            correction=correction,
            membership=item.change.action if ref in membership else None,
            positions=positions,
            input_positions=positions,
            binding_revision=item.binding.revision,
            other_target=target,
            combine=len(items) > 1,
            assess=assess,
        )
        uses.append((use, origin(item, writer)))
    decisions = decide_processing(tx, ctx, uses)
    for writer in models.values():
        _compare(writer, model, (Operation(),))
    return decisions, models


def _compose(
    tx,
    ctx,
    items,
    models,
    decisions,
    parts,
    model,
    rules,
    limit,
    content,
    *,
    revision=False,
):
    if content and not parts:
        from .derived import fixed_content

        return fixed_content(tx, ctx, content, model, rules, limit)
    slices = []
    for part in parts:
        item = items[part.submission]
        grant = decisions[item.id]
        batch = item.batch
        p = grant.permissions
        if any(
            src.fields is not None
            and any(
                c.path not in src.fields
                for c in decisions[src.submission].permissions.internal
            )
            for src in part.sources
        ):
            raise ReadError("selection_not_admitted")
        binding = item.binding
        source = models[binding.contract]
        scope = storage.ReadScope(
            frozenset(_leaves(model)),
            frozenset(part.positions),
            rules.allow_partial and p.allow_partial,
            p.max_members or limit,
            tuple(
                condition
                for src in part.sources
                for condition in decisions[src.submission].permissions.internal
            ),
        )
        fixed = storage.resolve_slice(
            submission=item.id,
            source=binding.source,
            binding_revision=binding.revision,
            model=source,
            received=batch.received,
            valid=batch.valid,
            coverage=part.coverage or batch.coverage,
            missing=batch.missing,
            excess=batch.excess,
            scope=scope,
            max_members=limit,
            selected=part.positions,
        )
        slices.append(replace(fixed, contributors=part.sources))
    if (
        not content
        and not revision
        and len(parts) > 1
        and model.descriptor.ordered
        and not rules.ordered_parts
    ):
        raise ReadError("order_unproven")
    fixed = storage.compose_slice(
        tuple(slices),
        target=model,
        ordered=model.descriptor.ordered,
        max_members=limit,
        content=content,
    )
    if model.descriptor.coverage == "complete" and fixed.coverage != "complete":
        raise ReadError("incomplete_input")
    return fixed


def _reference_term(d: Decision):
    term = d.permissions.reference_until
    return min(d.expires, term) if term else None


def _uncovered(tx, fixed, terms, until, independent):
    if fixed.content and isinstance(fixed.parts[0], storage.ComputedPart):
        if not storage.covers_copy(tx, fixed.content, fixed.positions, until):
            raise ReadError("independent_copy_required")
        return None
    needed = {
        s
        for s, _ in storage.requires_copy(
            tuple(src for part in fixed.parts for src in part.contributors),
            terms,
            until,
            independent,
        )
    }
    if not needed:
        return None
    copy = {
        i
        for logical, part in storage.segments(fixed)
        if any(src.submission in needed for src in part.contributors)
        for i in logical
    }
    if fixed.content and storage.covers_copy(tx, fixed.content, copy, until):
        return None
    return copy


def _retention(tx, fixed, decisions, rules, now):
    terms = {
        src.submission: _reference_term(decisions[src.submission])
        for part in fixed.parts
        for src in part.contributors
    }
    copy = _uncovered(tx, fixed, terms, rules.retain_until, rules.independent)
    if not copy:
        return None
    # 引用期限不是另存许可。每份来源只对其实际贡献的部分负责。
    for logical, part in storage.segments(fixed):
        if not copy.isdisjoint(logical):
            for src in part.contributors:
                terms[src.submission] = decisions[src.submission].permissions.copy_until
    if any(
        not term or term <= now or rules.retain_until and term < rules.retain_until
        for term in terms.values()
    ):
        raise ReadError("independent_copy_required")
    return copy, min(terms.values())


def _candidates(differences):
    return [d for d in differences if d.effect in ("retain", "modify", "add")]


@dataclass(frozen=True)
class Assessment:
    dataset: UUID
    selection: UUID | None
    base: storage.CompositeSlice | None
    incoming: ingestion.Submission
    decisions: dict[UUID, Decision]
    differences: tuple[ingestion.Difference, ...]
    pending: tuple[str, ...]
    audit_ref: UUID | None
    quality: QualityAssessment | None
    requirement: UUID
    verdict: str | None
    parts: tuple[SourcePart, ...]
    model: ResolvedModel
    values: tuple[dict, ...]


def _revised_parts(assessment):
    """沿用已有段，只有字段来源分裂才附加同位置贡献。主段负责下次源修订匹配。"""
    incoming = assessment.incoming
    previous = [
        (part, j) for part in assessment.parts for j in range(len(part.positions))
    ]
    leaves = frozenset(_leaves(assessment.model))
    runs = []
    for d in _candidates(assessment.differences):
        origins = []
        if d.effect == "retain" and d.reason != "same_revision" or d.merged is not None:
            old, index = previous[d.prior]
            changed = frozenset(
                p for p in leaves if any(p[: len(path)] == path for path in d.fields)
            )
            if changed:
                origins.append((incoming.id, d.incoming, changed))
            for source in old.sources:
                keep = (
                    source.fields if source.fields is not None else leaves
                ) - changed
                if keep:
                    origins.append((source.submission, source.positions[index], keep))
        else:
            origins.append((incoming.id, d.incoming, leaves))
        key = tuple(
            (ref, fields if fields != leaves else None) for ref, _, fields in origins
        )
        if not runs or runs[-1][0] != key:
            runs.append((key, [[] for _ in origins]))
        for slot, (_, pos, _) in zip(runs[-1][1], origins, strict=True):
            slot.append(pos)
    result = []
    for n, (key, slots) in enumerate(runs):
        head, *others = [
            SourcePart(
                "member" if i == 0 else f"field_{i}", n, ref, tuple(slots[i]), fields
            )
            for i, (ref, fields) in enumerate(key)
        ]
        result.append(replace(head, others=tuple(others)))
    return tuple(result) or (SourcePart("empty", 0, incoming.id, ()),)


def _delta(assessment):
    return [
        {
            "effect": d.effect,
            "incoming": d.incoming,
            "prior": d.prior,
            "reason": d.reason,
            "fields": d.fields,
        }
        for d in assessment.differences
        if d.reason != "unchanged"
    ]


def prepare_changes(
    tx: Session,
    assessment: Assessment,
    content: UUID,
    decision: UUID,
    until,
    *,
    parts=None,
    rules=None,
    now=None,
):
    """沿已核差异固定载体。仅合并值或保留承诺要求的范围另存。"""
    if assessment.pending:
        raise ReadError("insufficient_evidence")
    candidates = _candidates(assessment.differences)
    if parts is None:
        parts = _revised_parts(assessment)
    sources = [
        tuple(s.submission for s in p.sources) for p in parts for _ in p.positions
    ]
    grants = assessment.decisions
    retained = {i: d.prior for i, d in enumerate(candidates) if d.reason == "unchanged"}
    shared = {}
    expiries = {}
    if retained:
        old = storage.physical_locations(tx, assessment.base)
        locations = [loc for group in old for loc in group]
        shared = {i: locations[pos] for i, pos in retained.items()}
        expiries = storage.carrier_expiries(tx, {ref for ref, _ in shared.values()})
    members = {}
    terms = []
    for i, d in enumerate(candidates):
        # 既有受管行可直接承担新期限时沿用，不能以原件引用期延长已合并行的寿命。
        expiry = expiries.get(shared[i][0]) if i in shared else None
        if expiry and (not until or expiry >= until):
            terms.append(expiry)
            continue
        if not (
            expiry
            or d.merged is not None
            or rules
            and rules.independent
            or (
                until
                and any(
                    not (term := _reference_term(grants[ref])) or term < until
                    for ref in sources[i]
                )
            )
        ):
            continue
        for ref in sources[i]:
            term = grants[ref].permissions.copy_until
            if not term or until and term < until or now and term <= now:
                raise ReadError("independent_copy_required")
            terms.append(term)
        members[i] = assessment.values[i]
        shared.pop(i, None)
    # 普通追加、移除和完整替换可直接沿组成取值。
    if not terms:
        return None
    incoming = {
        i: d.incoming
        for i, d in enumerate(candidates)
        if i not in members and i not in retained
    }
    if incoming:
        ref = assessment.incoming.id
        source = storage.choose_representations(tx, {ref})[ref]
        shared.update((i, source.at(pos)) for i, pos in incoming.items())
    return storage.prepare_representation(
        tx,
        content=content,
        members=members,
        shared=shared,
        decision=decision,
        until=until or min(terms),
    )


def _complete_change(base, item, differences):
    if item.batch.coverage != "complete" or any(
        d.effect == "pending" for d in differences
    ):
        return False
    if not base or base.coverage == "complete":
        return True
    return item.change.action == "replace" and all(
        d.incoming is not None for d in _candidates(differences)
    )


def _correction_quality(tx, prior, model, rule, values, differences, complete, at):
    # 候选位置按差异顺序定位；只把缺证的完整成员交给 M04，不创建内容版。
    candidates = _candidates(differences)
    changes = [
        Change(d.prior, None if d.effect == "modify" and d.merged is None else d.fields)
        for d in candidates
    ]
    plan = assess_quality(prior, rule, model.descriptor, changes, at)
    rows = [values[i] for i in plan.inspect]
    results = (
        observe_values(tx, model.descriptor, rows, rule.predicate, rule.eligibility)
        if rows
        else []
    )
    return plan.finish(results, complete=complete)


def verify_correction_in(tx, ctx, ref, correction, previous, assessment, selection):
    """按评估时的已选版本复核当前资格。查证不重跑差异、规则或采用。"""
    row = tx.execute(
        """SELECT p.revision_id,a.revision_id,e.grant_id,e.details->'sources',
                  d.grant_id,d.details->'sources'
           FROM storage.adoption p
           JOIN governance.audit e ON e.id=%s AND e.action='assess_correction'
             AND e.result='allowed' AND e.details->>'selection'=p.id::text
             AND e.details->>'submission'=%s AND e.target->>'ref'=p.dataset_id::text
           LEFT JOIN storage.adoption a ON a.previous_id=p.id AND a.id=%s
           LEFT JOIN governance.audit d ON d.id=a.decision_id
           WHERE p.id=%s AND p.dataset_id=%s""",
        (assessment, str(correction), selection, previous, ref),
    ).fetchone()
    if not row or selection and not row[1]:
        raise ReadError("not_found")
    base, adopted, prior, sources, applied, inputs = row
    domain = ingestion.domain_of(ctx)
    _, revision, _, _ = storage.content_target(tx, domain, base, adopted=True)
    model = resolve_model(tx, domain, revision=revision)
    item = ingestion.get_submission(tx, domain, correction)
    target = Target(kind="dataset", ref=ref)
    use = Use("adopt", target, fields=_leaves(model), correction=item.change.action)
    parents = (model.revision, model.definition_id, base) + (
        (adopted,) if adopted else ()
    )
    authority = decide_use(tx, ctx, use, ancestors=parents)
    if authority.grant_id != prior or adopted and authority.grant_id != applied:
        raise Denied(use, "approval_changed")
    parts = storage.composition(tx, base)
    items, membership = _inputs(tx, domain, base, parts, adopting=False)
    items[item.id] = item
    incoming = SourcePart("change", 0, item.id, item.batch.valid)
    grants, _ = _authorize_parts(
        tx,
        ctx,
        model,
        items,
        (*parts, incoming),
        target,
        False,
        membership,
        incoming=item.id,
    )
    current = {str(k): str(v.grant_id) for k, v in grants.items()}
    if current != sources or adopted and current != inputs:
        raise Denied(use, "approval_changed")


def assess_in(tx, ctx, ref, item, limit, *, quality=False, request=None):
    """U02 只评估当前确定前态。审计编号不能作为采用凭据。"""
    if not item.change:
        raise ingestion.IntakeError("invalid_change")
    domain = ingestion.domain_of(ctx)
    scope = item.change.scope_key or ""
    dataset = storage.dataset(tx, domain, ref)
    head = storage.heads(tx, ref).get(scope)
    model = resolve_model(
        tx, domain, revision=head.model if head else dataset.model_revision
    )
    selection, base = (head.selection, head.content) if head else (None, None)
    target = Target(kind="dataset", ref=ref)
    rules = Requirements.model_validate(dataset.rules)
    assessing = bool(quality or request) and rules.requires("adoption")
    use = Use(
        "adopt",
        target,
        fields=_leaves(model),
        correction=item.change.action,
        assess=assessing,
        approve=bool(request and request.approval == "inline"),
    )
    parents = (model.revision, model.definition_id) + ((base,) if base else ())
    approval = decide_use(tx, ctx, use, ancestors=parents)
    check = _adoption_rule(rules, ctx.purpose) if assessing else None
    if scope not in (dataset.partitions or ("",)):
        raise ReadError("scope_conflict")
    if request:
        if request.expected_selection != selection:
            raise ReadError("selection_conflict")
        if (request.scope_key or "") != scope:
            raise ReadError("scope_conflict")
        if (
            request.requirement != dataset.requirement
            or request.model_revision != model.revision
        ):
            raise ReadError("requirement_conflict")
    parts = storage.composition(tx, base) if base else ()
    if base and not parts:
        # 派生行没有原始提交的跨版成员身份。修订先变更真实输入，再按生产规则求值。
        raise ReadError("correction_unresolved")
    items, membership = (
        _inputs(tx, domain, base, parts, adopting=bool(request)) if parts else ({}, {})
    )
    items[item.id] = item
    incoming = SourcePart("change", 0, item.id, item.batch.valid)
    grants, models = _authorize_parts(
        tx,
        ctx,
        model,
        items,
        (*parts, incoming),
        target,
        check is not None,
        membership,
        incoming=item.id,
    )
    if item.batch.received > limit:
        raise ReadError("input_limit")
    writer = models[item.binding.contract]
    # 变化资格来自本次绑定。合并后的整行、候选键和顺序按当前目标解释。
    model = replace(model, changes=writer.changes)
    permissions = grants[item.id].permissions
    if permissions.internal or (
        item.change.action == "replace"
        and any(
            g.permissions.positions is not None or g.permissions.internal
            for g in grants.values()
        )
    ):
        raise Denied(
            use, "incomplete_authority", grants[item.id].grant_id, visible=True
        )
    fixed = None
    before = []
    if base:
        fixed = _compose(
            tx,
            ctx,
            items,
            models,
            grants,
            parts,
            model,
            rules,
            limit,
            base,
        )
        old = storage.open_read(
            tx, fixed, tuple((key,) for key in model.descriptor.fields), limit
        )
        if len(old.members) != len(fixed.positions):
            raise Denied(use, "incomplete_authority", approval.grant_id, visible=True)
        for logical, part in storage.segments(fixed):
            before.extend(
                ingestion.Prior(part.submission, pos, old.members[i])
                for i, pos in zip(logical, part.positions, strict=True)
            )
    disputes = ingestion.disputed(tx, items)
    material = storage.read_material(tx, item.id, item.batch.valid)
    differences, pending = ingestion.assess_correction(
        model, item, material, before, items, disputes, base, permissions.allow_partial
    )
    candidates = _candidates(differences)
    values = tuple(
        d.merged
        if d.merged is not None
        else material[d.incoming]
        if d.incoming is not None
        else before[d.prior].value
        for d in candidates
    )
    result = None
    verdict = "not_required" if quality else None
    if check:
        prior = _usable_evidence(tx, ctx, ref, scope, base, selection=selection)
        at = tx.execute("SELECT statement_timestamp()").fetchone()[0]
        complete = not pending and _complete_change(fixed, item, differences)
        result = _correction_quality(
            tx, prior, model, check, values, differences, complete, at
        )
        verdict = result.verdict(check, ctx.purpose, at)
    audit_ref = (
        None
        if request
        else audit(
            tx,
            ctx,
            Use("assess_correction", target),
            "allowed",
            approval.grant_id,
            submission=str(item.id),
            selection=str(selection) if selection else None,
            sources={str(k): str(v.grant_id) for k, v in grants.items()},
            pending=pending,
            **(
                {"quality": verdict, "requirement": str(dataset.requirement)}
                if quality
                else {}
            ),
        )
    )
    outcome = Assessment(
        ref,
        selection,
        fixed,
        item,
        grants,
        differences,
        pending,
        audit_ref,
        result,
        dataset.requirement,
        verdict,
        parts,
        model,
        values,
    )
    if request:
        return _commit_change(
            tx,
            ctx,
            dataset,
            request,
            approval,
            use,
            rules,
            items,
            models,
            outcome,
            limit,
        )
    return outcome


def _usable_evidence(tx, ctx, ref, scope, authorized_content, **anchor):
    """原始观察可能来自另一内容版。来件独立获准时，禁用原版只阻止沿用其观察。"""
    prior = prior_evidence(tx, ref, scope, **anchor)
    if prior:
        unchecked = {prior.content, prior.origin_content} - {None, authorized_content}
        if unchecked:
            read = Use("read", Target(kind="content", ref=unchecked.pop()))
            if restrictions(tx, ctx, read, tuple(unchecked)):
                return None
    return prior


def _assess_fixed(
    tx,
    ctx,
    dataset,
    request: Candidate | JudgmentInput,
    fixed,
    decisions,
    check,
    scope,
    judgment,
):
    key = () if request.content else fixed.model.descriptor.key
    if not check:
        observe(tx, fixed, key, None, None, ())
        return None
    prior = _usable_evidence(
        tx,
        ctx,
        dataset.id,
        scope,
        fixed.content,
        selection=request.expected_selection
        if isinstance(request, Candidate)
        else None,
        content=request.content,
        judgment=judgment,
    )
    locations = defaultdict(deque)
    if prior:
        previous = (
            storage.composition(tx, prior.content) if not fixed.content else fixed.parts
        )
        for i, identity in enumerate(
            (p.submission, pos) for p in previous for pos in p.positions
        ):
            locations[identity].append(i)
    changes = []
    for part in fixed.parts:
        ref = part.submission
        # 同一授权下的已核成员可以沿用。改变隐藏筛选条件后必须重新核准入。
        reauthorize = prior and any(
            decisions[src.submission].permissions.internal
            and prior.sources.get(str(src.submission))
            != str(decisions[src.submission].grant_id)
            for src in part.contributors
        )
        for pos in part.positions:
            old = locations[ref, pos]
            changes.append(
                Change(old.popleft() if old else None, None if reauthorize else ())
            )
    if (
        prior
        and prior.descriptor.key == key
        and all(c.prior is not None for c in changes)
    ):
        key = ()
    at = tx.execute("SELECT statement_timestamp()").fetchone()[0]
    plan = assess_quality(prior, check, fixed.model.descriptor, changes, at)
    if judgment and not plan.aggregate:
        raise ReadError("judgment_inapplicable")
    inspect = set(plan.inspect)
    if len(inspect) == len(changes):
        results = observe(tx, fixed, key, check.predicate, check.eligibility)
    elif key:
        results = observe(tx, fixed, key, check.predicate, check.eligibility, inspect)
    else:
        # 观察可沿用并不保证内容仍可重读。未重扫的来源仍需有可用表示。
        selected = storage.subset(fixed, inspect)
        if fixed.content:
            storage.physical_locations(tx, fixed)
        else:
            untouched = {p.submission for p in fixed.parts} - {
                p.submission for p in selected.parts
            }
            if untouched:
                storage.choose_representations(tx, untouched)
        results = (
            observe(tx, selected, (), check.predicate, check.eligibility)
            if inspect
            else []
        )
    return plan.finish(results, complete=fixed.coverage == "complete")


class Datasets:
    def __init__(self, db: Database, ctx: RequestContext, confirm=lambda value: value):
        self.db = db
        self.ctx = ctx
        self.domain = ingestion.domain_of(ctx)
        self.confirm = confirm

    def register(self, namespace, key, revision, partitions, rules):
        with authorized_transaction(self.db, self.ctx) as tx:
            decision = require(
                tx, self.ctx, Use("register_dataset", Target(kind="domain"))
            )
            require(tx, self.ctx, Use("bind", Target(kind="revision", ref=revision)))
            model = resolve_model(tx, self.domain, revision=revision)
            if model.contract_revision or len(set(partitions)) != len(partitions):
                raise ReadError("invalid_dataset")
            approval = _validate_rules(tx, self.ctx, [model], rules)
            admit_new_use(tx, "adoption", revision)
            ref = storage.register_dataset(
                tx, self.domain, namespace, key, revision, partitions
            )
            requirement = storage.set_requirements(
                tx, ref, rules.model_dump(mode="json"), UUID(decision), approval
            )
            return self.confirm(DatasetReceipt(dataset=ref, requirement=requirement))

    def change(self, ref, expected, rules):
        with authorized_transaction(self.db, self.ctx) as tx:
            decision = require(
                tx, self.ctx, Use("manage_dataset", Target(kind="dataset", ref=ref))
            )
            target = storage.dataset(tx, self.domain, ref, change=True)
            if expected != target.requirement:
                raise ReadError("requirement_conflict")
            models = (
                resolve_model(tx, self.domain, revision=r)
                for r in storage.current_models(tx, target)
            )
            approval = _validate_rules(
                tx, self.ctx, models, rules, Requirements.model_validate(target.rules)
            )
            requirement = storage.set_requirements(
                tx, ref, rules.model_dump(mode="json"), UUID(decision), approval
            )
            return self.confirm(DatasetReceipt(dataset=ref, requirement=requirement))

    def assess_correction(
        self, ref: UUID, submission: UUID, *, quality=False
    ) -> Assessment:
        with authorized_transaction(self.db, self.ctx) as tx:
            item = ingestion.get_submission(tx, self.domain, submission)
            return assess_in(
                tx, self.ctx, ref, item, self.db.settings.max_members, quality=quality
            )

    def judge(self, request: JudgmentInput) -> JudgmentResult:
        """U04 仅对固定版作决定。重核不改选择，批准不能覆盖缺证或失败。"""
        with authorized_transaction(self.db, self.ctx) as tx:
            ctx = self.ctx
            content = request.content
            ref, revision, count, scope = storage.content_target(
                tx, self.domain, content
            )
            target = Target(kind="dataset", ref=ref)
            model = resolve_model(tx, self.domain, revision=revision)
            use = Use(request.action, target, fields=_leaves(model), assess=True)
            parents = (revision, model.definition_id, content)
            authority = decide_use(tx, ctx, use, ancestors=parents)
            dataset = storage.dataset(tx, self.domain, ref)
            if request.requirement != dataset.requirement:
                raise ReadError("requirement_conflict")
            rules = Requirements.model_validate(dataset.rules)
            check = rules.rule_for(request.stage, ctx.purpose)
            if not check:
                raise ReadError("rule_inapplicable")
            _bind_rules(model, Requirements(quality=check))
            prior = None
            if request.prior:
                prior = decision_basis(
                    tx, request.prior, content, dataset.requirement, check, "assessment"
                )
                if not prior or not check.require_approval:
                    raise ReadError("judgment_inapplicable")
            parts = storage.composition(tx, content)
            items, membership = _inputs(tx, self.domain, content, parts)
            decisions, models = _authorize_parts(
                tx, ctx, model, items, parts, target, True, membership
            )
            fixed = _compose(
                tx,
                ctx,
                items,
                models,
                decisions,
                parts,
                model,
                rules,
                self.db.settings.max_members,
                content,
            )
            assessment = _assess_fixed(
                tx, ctx, dataset, request, fixed, decisions, check, scope, prior
            )
            storage.share_content(tx, [content])
            if storage.dataset(tx, self.domain, ref).requirement != dataset.requirement:
                raise ReadError("requirement_conflict")
            recheck(tx, ctx, use, authority, parents)
            now = _decision_time(tx, authority, decisions)
            verdict = assessment.verdict(check, ctx.purpose, now)
            if verdict == "rule_inapplicable" or (
                request.prior and verdict != "passed"
            ):
                raise ReadError(verdict)
            decision = audit(
                tx,
                ctx,
                use,
                "allowed",
                authority.grant_id,
                content=str(content),
                basis=request.basis,
                sources={str(k): str(v.grant_id) for k, v in decisions.items()},
            )
            if request.prior:
                judgment = record_approval(
                    tx, content, dataset.requirement, decision, check.stage, prior
                )
            else:
                judgment = record_judgment(
                    tx,
                    content,
                    dataset.requirement,
                    decision,
                    assessment,
                    check,
                    _gaps(items),
                    verdict,
                )
            observation = assessment.observation
            return self.confirm(
                JudgmentResult(
                    dataset=ref,
                    requirement=dataset.requirement,
                    content=content,
                    scope_key=scope or None,
                    member_count=count,
                    stage=check.stage,
                    purpose=ctx.purpose,
                    action=request.action,
                    judgment=judgment,
                    decision=decision,
                    verdict=verdict,
                    prior=prior,
                    approval_required=verdict == "passed"
                    and check.require_approval
                    and not prior,
                    observation=observation,
                    rates=observation.rates(),
                    gaps=observation.gaps(),
                    evidence_until=assessment.expires_at(check),
                    evidence=assessment.reference or prior or judgment,
                    inherited=assessment.plan.inherited_count,
                    rechecked=len(assessment.plan.inspect),
                    coverage=fixed.coverage,
                )
            )

    def adopt(self, ref: UUID, request: Candidate) -> AdoptResult:
        with authorized_transaction(self.db, self.ctx) as tx:
            return self.confirm(self._adopt(tx, ref, request))

    def _adopt(self, tx: Session, ref: UUID, request: Candidate):
        if request.result_ref:
            from .derived import adopt_reference

            return adopt_reference(tx, self.db, self.ctx, ref, request)
        if request.correction:
            item = ingestion.get_submissions(
                tx, self.domain, {request.correction}, adopting=True
            )[request.correction]
            return assess_in(
                tx, self.ctx, ref, item, self.db.settings.max_members, request=request
            )
        target = Target(kind="dataset", ref=ref)
        scope = request.scope_key or ""
        dataset = storage.dataset(tx, self.domain, ref)
        head = storage.heads(tx, ref).get(scope)
        current = head.model if head else dataset.model_revision
        existing = request.migration.content if request.migration else request.content
        revision = request.model_revision if existing else current
        model = resolve_model(tx, self.domain, revision=revision)
        rules = Requirements.model_validate(dataset.rules)
        use = Use(
            "adopt",
            target,
            fields=_leaves(model),
            assess=rules.requires("adoption"),
            approve=request.approval == "inline",
        )
        parents = (model.revision, model.definition_id)
        if existing:
            parents += (existing, current)
        approval = decide_use(tx, self.ctx, use, ancestors=parents)
        if (
            request.model_revision != model.revision
            or request.requirement != dataset.requirement
        ):
            raise ReadError("requirement_conflict")
        if scope not in (dataset.partitions or ("",)):
            raise ReadError("scope_conflict")
        check = _adoption_rule(rules, self.ctx.purpose) if use.assess else None
        prior = None
        if isinstance(request.approval, UUID):
            if check and check.require_approval:
                prior = decision_basis(
                    tx,
                    request.approval,
                    existing,
                    dataset.requirement,
                    check,
                    "approval",
                )
            if not prior:
                raise ReadError("judgment_inapplicable")
        migration = None
        if request.migration and (
            not head
            or (head.selection, head.content) != (request.expected_selection, existing)
        ):
            raise ReadError("selection_conflict")
        if revision != current:
            if model.contract_revision:
                raise ReadError("incompatible_input")
            require(tx, self.ctx, Use("manage_dataset", target))
            binding = require(
                tx, self.ctx, Use("bind", Target(kind="revision", ref=revision))
            )
            _bind_rules(model, rules)
            if request.migration:
                original = resolve_model(tx, self.domain, revision=current)
                migration = _migration_basis(
                    tx,
                    self.ctx,
                    original,
                    model,
                    rules,
                    request.migration.readers,
                    binding,
                )
        elif request.migration:
            raise ReadError("incompatible_input")
        if existing:
            source = replace(
                dataset, model_revision=revision if request.content else current
            )
            _, parts = storage.selected_parts(tx, source, scope, existing)
            if not parts and revision != current:
                raise ReadError("incompatible_input")
            items, membership = _inputs(tx, self.domain, existing, parts)
        else:
            refs = {p.submission for p in request.parts}
            items = ingestion.get_submissions(tx, self.domain, refs, adopting=True)
            membership = {}
            parts = _source_parts(request, items)
        seed = not existing and any(item.change for item in items.values())
        # 01.3 只允许完整记录作为首次种子，不能绕过差异判定覆盖已有版。
        if seed and (
            request.expected_selection
            or any(
                not item.records
                or (
                    item.change
                    and (
                        (item.change.scope_key or "") != scope
                        or item.change.base_content
                    )
                )
                for item in items.values()
            )
        ):
            raise ReadError("correction_required")
        decisions, models = _authorize_parts(
            tx, self.ctx, model, items, parts, target, check is not None, membership
        )
        if seed:
            ingestion.check_seed(items, parts, ingestion.disputed(tx, items), models)
        fixed = _compose(
            tx,
            self.ctx,
            items,
            models,
            decisions,
            parts,
            model,
            rules,
            self.db.settings.max_members,
            existing,
        )
        assessment = _assess_fixed(
            tx, self.ctx, dataset, request, fixed, decisions, check, scope, prior
        )
        return _commit(
            tx,
            self.ctx,
            dataset,
            request,
            use,
            approval,
            rules,
            items,
            parts,
            fixed,
            decisions,
            assessment,
            migration=migration,
        )


def _commit_change(
    tx, ctx, dataset, request, approval, use, rules, items, models, outcome, limit
):
    item = outcome.incoming
    pending = [d for d in outcome.differences if d.effect == "pending"]
    if outcome.pending or (
        pending
        and (
            not rules.allow_partial
            or not outcome.decisions[item.id].permissions.allow_partial
        )
    ):
        raise ReadError("correction_unresolved")
    if item.change.action != "replace" and not any(
        d.effect in ("modify", "add", "exit") for d in outcome.differences
    ):
        raise ReadError("correction_unresolved")
    parts = _revised_parts(outcome)
    fixed = _compose(
        tx,
        ctx,
        items,
        models,
        outcome.decisions,
        parts,
        outcome.model,
        rules,
        limit,
        None,
        revision=True,
    )
    if not _complete_change(outcome.base, item, outcome.differences):
        if fixed.model.descriptor.coverage == "complete":
            raise ReadError("incomplete_input")
        fixed = replace(fixed, coverage="partial")
    return _commit(
        tx,
        ctx,
        dataset,
        request,
        use,
        approval,
        rules,
        items,
        parts,
        fixed,
        outcome.decisions,
        outcome.quality,
        outcome,
    )


def _commit(
    tx,
    ctx,
    dataset,
    request,
    use,
    approval,
    rules,
    items,
    parts,
    fixed,
    decisions,
    assessment,
    change=None,
    migration=None,
):
    ref = dataset.id
    scope = request.scope_key or ""
    check = rules.rule_for("adoption", ctx.purpose)
    # 只在提交阶段协调同一数据集的版号与分区。读取锁定之后的真实前态。
    current = storage.dataset(tx, ingestion.domain_of(ctx), ref, change=True)
    if current.requirement != request.requirement:
        raise ReadError("requirement_conflict")
    active = storage.current_selections(tx, ref)
    previous, base, number = active.get(scope, (None, None, 0))
    if request.expected_selection != previous:
        raise ReadError("selection_conflict")
    # 迁出旧版仍可使用其原始证据。只核本次将要采用的解释与明确承诺的读方。
    readers = request.migration.readers if request.migration else ()
    admit_new_use(
        tx, "adoption", fixed.model.revision, *(r.reader_revision for r in readers)
    )
    if dataset.partitions:
        storage.check_disjoint(tx, active, scope, parts)
    # 接替关系本身不构成读取。仅复核本次实际使用的基版或指定版。
    anchor = change.base.content if change and change.base else fixed.content
    parents = (fixed.model.revision, fixed.model.definition_id)
    if anchor:
        storage.share_content(tx, [anchor])
        parents += (anchor,)
    recheck(tx, ctx, use, approval, parents)
    now = _decision_time(tx, approval, decisions)
    if check:
        verdict = assessment.verdict(check, ctx.purpose, now)
        if verdict != "passed":
            raise ReadError(verdict)
        if check.require_approval and not request.approval:
            raise ReadError("approval_required")
    if request.approval and not (check and check.require_approval):
        raise ReadError("judgment_inapplicable")
    if change:
        positions = [
            d.incoming
            for d in change.differences
            if d.effect != "pending" and d.incoming is not None
        ]
        if change.model.changes.identity == "source_key":
            ingestion.confirm_revisions(tx, change.incoming, positions)
    elif not fixed.content:
        for item in items.values():
            if item.change:
                ingestion.confirm_revisions(
                    tx,
                    item,
                    [i for p in parts if p.submission == item.id for i in p.positions],
                )
    retention = None if change else _retention(tx, fixed, decisions, rules, now)
    content = request.content or storage.store_revision(
        tx,
        dataset,
        scope,
        base,
        fixed,
        parts,
        correction=change.incoming.id if change else None,
        changes=_delta(change) if change else None,
    )
    decision = audit(
        tx,
        ctx,
        use,
        "allowed",
        approval.grant_id,
        content=str(content),
        basis=request.basis,
        **({"migration": migration} if migration else {}),
        sources={str(k): str(v.grant_id) for k, v in decisions.items()},
    )
    if change:
        candidate = prepare_changes(
            tx,
            change,
            content,
            decision,
            rules.retain_until,
            parts=parts,
            rules=rules,
            now=now,
        )
        if candidate:
            storage.activate_representation(tx, candidate)
    elif retention:
        positions, until = retention
        candidate = storage.prepare_copy(tx, fixed, content, positions, decision, until)
        storage.activate_representation(tx, candidate)
    elif migration:
        storage.share_representation(tx, fixed, content, decision)
    judgment = None
    release = request.approval if isinstance(request.approval, UUID) else None
    if check:
        judgment = record_judgment(
            tx,
            content,
            dataset.requirement,
            decision,
            assessment,
            check,
            _gaps(items),
            verdict,
            release,
        )
        if request.approval == "inline":
            release = record_approval(
                tx, content, dataset.requirement, decision, check.stage, judgment
            )
    selection, adopted_at = storage.select_revision(
        tx, dataset, scope, previous, number + 1, content, decision, judgment
    )
    return AdoptResult(
        dataset=ref,
        requirement=dataset.requirement,
        content=content,
        selection=selection,
        adopted_at=adopted_at,
        decision=decision,
        judgment=judgment,
        approval=release,
        quality=QualitySummary.summarize(
            ctx.purpose,
            assessment.observation,
            len(assessment.plan.inspect),
            assessment.expires_at(check),
        )
        if check
        else None,
        member_count=len(fixed.positions),
        pending_positions=tuple(
            d.incoming
            for d in change.differences
            if d.effect == "pending" and d.incoming is not None
        )
        if change
        else (),
        coverage=fixed.coverage,
    )


def _decision_time(tx, authority, decisions):
    now = tx.execute("SELECT clock_timestamp()").fetchone()[0]
    if any(d.expires <= now for d in (authority, *decisions.values())):
        raise ReadError("authority_expired")
    return now


def _gaps(items):
    return [
        {
            "submission": str(ref),
            "received": item.batch.received,
            "valid": len(item.batch.valid),
            "missing": item.batch.missing,
            "excess": item.batch.excess,
        }
        for ref, item in items.items()
    ]


@dataclass(frozen=True)
class PublicationReview:
    model: ResolvedModel
    scope: str
    requirement: UUID
    decision: UUID
    judgment: UUID | None
    missing: tuple[str, ...]
    expires: AwareDatetime


def review_publication(
    tx,
    ctx,
    ref,
    content,
    action,
    recipient,
    authority,
    approval,
    limit,
    retain_until,
    representation,
    *,
    virtual=False,
):
    """同 U04 按固定内容取证；选择不改采用记录，也不为弥补期限不足自行产生副本。"""
    domain = ingestion.domain_of(ctx)
    dataset = storage.dataset(tx, domain, ref)
    parent, revision, count, scope = storage.content_target(tx, domain, content)
    if parent != ref:
        raise ReadError("content_conflict")
    model = resolve_model(tx, domain, revision=revision)
    rules = Requirements.model_validate(dataset.rules)
    target = Target(kind="dataset", ref=ref)
    check = rules.rule_for("publication", ctx.purpose)
    use = Use(
        action, target, fields=_leaves(model), assess=bool(check), recipient=recipient
    )
    recheck(tx, ctx, use, authority, (content, revision, model.definition_id))
    if virtual != (count is None):
        raise ReadError("content_conflict")
    if virtual:
        from .derived import material

        if approval or check and check.require_approval:
            raise ReadError("judgment_inapplicable")
        produced = material(
            tx, ctx, content, model=model, virtual=True, publication=dataset.requirement
        )
        produced.review(tx, coordinate=True)
        decision = audit(
            tx,
            ctx,
            use,
            "allowed",
            authority.grant_id,
            recipient=recipient,
            content=str(content),
            virtual=True,
            requirement=str(dataset.requirement),
        )
        return PublicationReview(
            model, scope, dataset.requirement, decision, None, (), authority.expires
        )
    prior = None
    if approval:
        if check and check.require_approval:
            prior = decision_basis(
                tx, approval, content, dataset.requirement, check, "approval"
            )
        if not prior:
            raise ReadError("judgment_inapplicable")
    parts = storage.composition(tx, content)
    items, membership = _inputs(tx, domain, content, parts)
    decisions, models = _authorize_parts(
        tx, ctx, model, items, parts, target, bool(check), membership
    )
    fixed = _compose(
        tx, ctx, items, models, decisions, parts, model, rules, limit, content
    )
    missing = []
    if not check and rules.requires("publication"):
        missing.append("rule_inapplicable")
    if check:
        _bind_rules(model, Requirements(quality=check))
    until = max((t for t in (retain_until, rules.retain_until) if t), default=None)
    now = _decision_time(tx, authority, decisions)
    if retain_until and retain_until <= now:
        raise ReadError("release_expired")
    if representation:
        storage.verify_pin(tx, content, representation, until)
    references = {ref: _reference_term(d) for ref, d in decisions.items()}
    if _uncovered(tx, fixed, references, until, rules.independent):
        missing.append("independent_copy_required")
    assessment = None
    if check:
        request = JudgmentInput(
            content=content,
            requirement=dataset.requirement,
            stage="publication",
            action="assess_quality",
        )
        assessment = _assess_fixed(
            tx, ctx, dataset, request, fixed, decisions, check, scope, prior
        )
    else:
        observe(tx, fixed, (), None, None, ())
    decision = audit(
        tx,
        ctx,
        use,
        "allowed",
        authority.grant_id,
        recipient=recipient,
        content=str(content),
        sources={str(k): str(v.grant_id) for k, v in decisions.items()},
    )
    judgment = None
    terms = [authority.expires, *(d.expires for d in decisions.values())]
    if assessment:
        verdict = assessment.verdict(check, ctx.purpose, now)
        if verdict != "passed":
            missing.append(verdict)
        elif check.require_approval and not prior:
            missing.append("approval_required")
        if expiry := assessment.expires_at(check):
            terms.append(expiry)
        judgment = record_judgment(
            tx,
            content,
            dataset.requirement,
            decision,
            assessment,
            check,
            _gaps(items),
            verdict,
            approval,
        )
    return PublicationReview(
        model,
        scope,
        dataset.requirement,
        decision,
        judgment,
        tuple(missing),
        min(terms),
    )
