"""筛选探索问题，预留预算，再对选中的范围取数验证。"""

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from . import analytics, managed, operations, queries
from .analysis import records
from .analysis.exploration import (
    EXPLORATION_VERSION,
    Suggestion,
    comparable_rows,
    features,
    propose,
)
from .analysis.judgments import assess
from .analytics_io import audience, authorize, digest, document, prepare
from .computation.plan import CalculationError
from .model.targets import Content, Reference


@dataclass(frozen=True)
class Recheck:
    previous: UUID
    inputs: tuple


@dataclass(frozen=True)
class Schedule:
    decision: UUID
    definition: dict
    plans: tuple
    extra: tuple = ()
    columns: dict | None = None
    identity: tuple | None = None
    previous: UUID | None = None
    version: str = EXPLORATION_VERSION

    def reservation(self, ctx, capacity):
        question = digest(
            audience(ctx) | {"question": self.definition, "version": self.version}
        )
        scope = digest([p.key for p in self.plans])
        unique = {p.key: p for p in self.plans}
        steps = [*unique.values(), *self.extra]
        upper = {
            "observations": Decimal(sum(p.upper_bound(capacity) for p in steps)),
            "evaluations": Decimal(len(steps)),
        }
        if upper["observations"] > capacity:
            raise CalculationError("input_limit")
        return Reservation(question, scope, upper, self.previous)


@dataclass(frozen=True)
class Reservation:
    question: str
    scope: str
    upper: dict[str, Decimal]
    previous: UUID | None


@dataclass(frozen=True)
class Ticket:
    ref: UUID
    work: UUID
    reservation: Reservation
    kinds: tuple[str, ...]
    suggestion: Suggestion | None = None


def metadata(tx, sources, item):
    ctx = sources.ctx
    if isinstance(item.target, Reference):
        source, model, decision, _ = queries.describe_target(
            tx, ctx, item.target.ref, item.revision
        )
        identified = source, model
    else:
        identified = managed.identify(tx, ctx, item.address)
        _, model, decision = managed.describe(
            tx,
            ctx,
            item.address,
            sources.db.settings.max_members,
            identified=identified,
        )
        if item.revision and item.revision != model.revision:
            raise CalculationError("version_conflict")
    grant = decision.permissions
    allowed = grant.project & grant.describe & grant.disclose
    if grant.recipient != ctx.identity.response_recipient:
        allowed = frozenset()
    return model.descriptor, allowed, identified


def family(pending):
    target = pending.item.target
    if isinstance(target, Reference):
        return str(pending.fixed.source)
    return str(target.dataset if isinstance(target, Content) else target.ref)


def check_reference(active, reference):
    if (
        reference.item.role != active.item.role
        or reference.item.revision != active.item.revision
        or family(reference) != family(active)
    ):
        raise CalculationError("incompatible_input")


def _stop(reason, reopen, *, ref=None):
    return {
        "explorationRef": ref,
        "state": "deferred" if ref else "stopped",
        "reason": reason,
        "reopen": reopen,
        "cost": {"evaluations": 0, "observations": 0},
        "result": [],
    }


def reserve_in(observations, body):
    """提交预留后才取数。此时只保存有权解析的结构及计划，不携带成员。"""
    plan = _plan(observations, body)
    if not isinstance(plan, Schedule):
        return plan
    return admit(observations, plan)


def admit(observations, plan):
    tx, ctx = observations.tx, observations.ctx
    basis = plan.reservation(ctx, tx.settings.max_members)
    # 原尝试若异常退出，只有计量方已核完所有单位，才可再取相同切面。
    tx.execute(
        """UPDATE analytics.exploration e SET state='interrupted',
                reason='usage_reconciled',reopen='retry'
           WHERE e.question_key=%s AND e.scope_key=%s AND e.state IN ('reserved','uncertain')
             AND NOT EXISTS (SELECT FROM runtime.usage u WHERE u.work_id=e.work_id AND u.actual IS NULL)""",
        (basis.question, basis.scope),
    )
    row = tx.execute(
        """INSERT INTO analytics.exploration
           (decision_id,question_key,scope_key,method_version,state,reason,reopen,observations)
           VALUES (%s,%s,%s,%s,'admitted','planned','pending',%s)
           ON CONFLICT DO NOTHING RETURNING id""",
        (
            plan.decision,
            basis.question,
            basis.scope,
            plan.version,
            Jsonb(
                {
                    "definition": plan.definition,
                    "inputs": [document(p.item) for p in plan.plans],
                }
            ),
        ),
    ).fetchone()
    if not row:
        pending = tx.execute(
            """SELECT FROM analytics.exploration WHERE question_key=%s AND scope_key=%s
               AND state IN ('reserved','uncertain')""",
            (basis.question, basis.scope),
        ).fetchone()
        if pending is not None:
            return _stop("work_pending", "usage_reconciled")
        return _stop("no_new_evidence", "new_slice_or_method")
    ref = row[0]
    work = uuid4()
    try:
        operations.reserve(tx, ctx, work, basis.upper, purpose_kind="exploration")
    except operations.BudgetError as exc:
        reason = str(exc)
        if reason not in ("budget_missing", "budget_exhausted", "load_high"):
            raise
        reopen = "capacity_available" if reason == "load_high" else "budget_available"
        tx.execute(
            "UPDATE analytics.exploration SET state='deferred',reason=%s,reopen=%s WHERE id=%s",
            (reason, reopen, ref),
        )
        return _stop(reason, reopen, ref=ref)
    tx.execute(
        """UPDATE analytics.exploration SET state='reserved',work_id=%s WHERE id=%s""",
        (work, ref),
    )
    return Ticket(
        ref, work, basis, tuple(f.kind for f in (plan.columns or {}).values())
    )


def acquire(tx, ticket):
    # 人工核账会锁定同一任务，取得锁后需重读实耗，避免覆盖已核定的费用。
    row = tx.execute(
        """SELECT m.work_id FROM runtime.meter m JOIN analytics.exploration e ON e.work_id=m.work_id
           WHERE e.id=%s AND m.work_id=%s AND e.state='reserved' FOR UPDATE OF m,e""",
        (ticket.ref, ticket.work),
    ).fetchone()
    return (
        row is not None
        and tx.execute(
            "SELECT FROM runtime.usage WHERE work_id=%s AND actual IS NOT NULL LIMIT 1",
            (ticket.work,),
        ).fetchone()
        is None
    )


def _cost(observations):
    return {
        "observations": sum(len(obs.read.members) for obs in observations.inputs),
        "evaluations": len(observations.inputs),
    }


def interrupted(tx, observations, ticket):
    """查询已回滚。读取未完成时无法确定总量，保留原额度等待核账。"""
    if not acquire(tx, ticket):
        return
    uncertain = observations.read_pending
    if not uncertain:
        operations.settle(
            tx,
            observations.ctx,
            ticket.work,
            {k: Decimal(v) for k, v in _cost(observations).items()},
            f"exploration/{ticket.ref}/interrupted",
        )
    tx.execute(
        """UPDATE analytics.exploration SET state=%s,reason=%s,reopen=%s WHERE id=%s""",
        (
            "uncertain" if uncertain else "interrupted",
            "unresolved_usage" if uncertain else "execution_interrupted",
            "usage_reconciled" if uncertain else "retry",
            ticket.ref,
        ),
    )


def complete(observations, ticket, reason, evidence, assessment=None):
    tx = observations.tx
    ref, work = ticket.ref, ticket.work
    reopen = "new_slice_or_method"
    cost = _cost(observations)
    operations.settle(
        tx,
        observations.ctx,
        work,
        {k: Decimal(v) for k, v in cost.items()},
        f"exploration/{ref}",
    )
    evidence = evidence | {
        "cost": cost,
        "reads": [str(o.prior.ref) for o in observations.inputs],
    }
    tx.execute(
        """UPDATE analytics.exploration SET state='observed',
           reason=%s,reopen=%s,observations=observations||%s,assessment_id=%s WHERE id=%s""",
        (reason, reopen, Jsonb(evidence), assessment, ref),
    )
    return cost


def _finish(
    observations,
    ticket,
    candidates,
    validation,
    reason,
    *,
    material=None,
    limitations=(),
):
    ref, work = ticket.ref, ticket.work
    assessment = validation.get("assessmentRef") if validation else None
    evidence = {
        "material": material,
        "candidates": [
            {
                k: v
                for k, v in entry.items()
                if k in ("path", "kind", "reason", "check", "alternative", "suggestion")
            }
            for entry in candidates
        ],
    }
    cost = complete(observations, ticket, reason, evidence, assessment)
    return (
        {
            "explorationRef": ref,
            "workRef": work,
            "state": "observed" if candidates else "stopped",
            "reason": reason,
            "reopen": "new_slice_or_method",
            "cost": cost,
            "result": candidates,
            "validation": validation,
            "limitations": list(limitations),
        },
        {
            "actions": ["explore", "analyze"],
            "members": len(candidates),
            "method": EXPLORATION_VERSION,
            "workRef": str(work),
            "explorationRef": str(ref),
            "outputs": evidence["candidates"],
            "assessmentRef": assessment,
        },
    )


def _check_claim(observations, body, decision):
    tx = observations.tx
    claim = records.claim(tx, observations.ctx, body.claim_ref, change=True)
    prior = records.assessment(tx, claim.id)
    plans = [
        observations.restore_plan(claim.method, fact)
        for fact in records.evidence(tx, prior.id)
    ]
    if not claim.method.criterion.independent_by:
        return _stop("fixed_measurement", "different_question")
    item = observations.plan(body.inputs[0], claim.method)
    analytics._compatible(plans[0], item)
    if (
        tx.execute(
            """SELECT 1 FROM analytics.evidence e JOIN analytics.assessment a ON a.id=e.assessment_id
           WHERE a.claim_id=%s AND e.scope_digest=%s LIMIT 1""",
            (claim.id, item.key),
        ).fetchone()
        is not None
    ):
        return _stop("no_new_evidence", "new_slice_or_method")
    return Schedule(
        decision, {"claimRef": str(claim.id)}, (*plans, item), previous=prior.id
    )


def _review(observations, body, plan, ticket):
    result, _ = analytics.reassess(
        observations, body.claim_ref, Recheck(plan.previous, body.inputs)
    )
    validation = _verdict(result)
    reason = (
        "new_counterevidence" if result["verdict"] == "refuted" else "claim_rechecked"
    )
    return _finish(
        observations,
        ticket,
        [
            {
                "path": result["measure"],
                "kind": "claim_review",
                "reason": reason,
            }
        ],
        validation,
        reason,
        limitations=result["limitations"],
    )


def _verdict(result):
    return {
        k: result[k]
        for k in (
            "questionRef",
            "claimRef",
            "assessmentRef",
            "verdict",
            "independence",
            "evidenceRole",
            "independentWindows",
            "observedGroups",
            "missingEvidence",
        )
    }


def _confirm(observations, decision, active, held, chosen):
    method = chosen.method
    initial = observations.plan(active.item, method)
    confirmation = observations.plan(held.item, method)
    claim = analytics._register(
        observations.tx, observations.ctx, initial, method, confirmation
    )
    original = observations.read(initial)
    measured = analytics._measure(method, original)
    screening = assess(method.criterion, measured)
    _, first = analytics._record(
        observations,
        claim,
        decision,
        analytics._measurement(method, original, measured),
        [analytics._fact(initial, original, screening.role)],
        screening,
    )
    result, _ = analytics.reassess(
        observations,
        claim.id,
        Recheck(first, (confirmation.item,)),
    )
    return _verdict(result) | {"criterion": document(method.criterion)}


def _repeated(tx, question, material):
    return (
        tx.execute(
            """SELECT FROM analytics.exploration
           WHERE question_key=%s AND state='observed' AND observations->>'material'=%s LIMIT 1""",
            (question, material),
        ).fetchone()
        is not None
    )


def _material(observation, columns):
    if observation is None:
        return None
    rows = comparable_rows(observation.result, columns)
    return digest(
        {
            "rows": sorted(map(digest, rows)),
            "coverage": observation.descriptor.coverage,
            "truncated": observation.read.truncated,
        }
    )


def _plan(observations: analytics.Observations, body):
    tx, ctx, sources = observations.tx, observations.ctx, observations.sources
    decision = authorize(tx, ctx, "explore")
    authorize(tx, ctx, "analyze")
    if body.claim_ref:
        return _check_claim(observations, body, decision)
    descriptor, allowed, identified = metadata(tx, sources, body.inputs[0])
    available = features(descriptor, allowed, body.paths)
    if not available:
        return _stop("no_eligible_fields", "eligible_definition")
    if len(available) > sources.db.settings.max_members:
        raise CalculationError("input_limit")
    identity = None
    if body.confirmation:
        if len(descriptor.key) != 1 or descriptor.key[0] not in allowed:
            raise CalculationError("observation_key_required")
        identity = descriptor.key[0]
    # 单度量初筛与正式核验使用同一份投影；多度量只为入选主张补一份最小投影。
    columns = {
        "measure" if len(available) == 1 else f"f{i}": feature
        for i, feature in enumerate(available)
    }
    paths = {name: f.path for name, f in columns.items()}
    if identity:
        paths["identity"] = identity
    active = prepare(tx, sources, body.inputs[0], paths, identified=identified)
    plans = [active]
    reference = None
    held = None
    if body.reference:
        reference = prepare(tx, sources, body.reference, paths)
        check_reference(active, reference)
        plans.append(reference)
    extra = []
    if body.confirmation:
        held = prepare(tx, sources, body.confirmation, paths)
        analytics._compatible(active, held)
        plans.append(held)
        if len(columns) > 1:
            extra.append(active)
    definition = {
        "family": family(active),
        "version": str(active.item.revision),
        "features": [{"path": list(f.path), "kind": f.kind} for f in available],
        "reference": bool(reference),
        "confirmation": bool(held),
        "minimumSupport": body.minimum_support,
    }
    return Schedule(decision, definition, tuple(plans), tuple(extra), columns, identity)


def explore_in(observations: analytics.Observations, body, ticket):
    tx, ctx = observations.tx, observations.ctx
    if not acquire(tx, ticket):
        raise CalculationError("version_conflict")
    plan = _plan(observations, body)
    if (
        not isinstance(plan, Schedule)
        or plan.reservation(ctx, tx.settings.max_members) != ticket.reservation
    ):
        raise CalculationError("version_conflict")
    if body.claim_ref:
        return _review(observations, body, plan, ticket)
    active = plan.plans[0]
    reference = plan.plans[1] if body.reference else None
    held = plan.plans[-1] if body.confirmation else None
    columns = plan.columns
    current = observations.read(active)
    prior = observations.read(reference) if reference else None
    material = digest(
        {
            "current": _material(current, columns),
            "reference": _material(prior, columns),
            "confirmation": held.key if held else None,
        }
    )
    if _repeated(tx, ticket.reservation.question, material):
        return _finish(
            observations, ticket, [], None, "equivalent_material", material=material
        )
    candidates = propose(
        columns,
        current.result,
        prior.result if prior else None,
        body.minimum_support,
        min(tx.settings.max_members, body.max_candidates),
        plan.identity,
    )
    limitations = ["exploratory_only", "no_causal_inference"]
    if not reference:
        limitations.append("no_comparable_history")
    chosen = next((c for c in candidates if c.method), None)
    validation = None
    if chosen and held:
        if reference and held.item.target == reference.item.target:
            limitations.append("confirmation_already_seen")
        elif previous_incomplete(observations):
            limitations.append("incomplete_input")
        else:
            validation = _confirm(observations, plan.decision, active, held, chosen)
    elif held:
        limitations.append("no_testable_direction")
    reason = "candidate_screened"
    if validation:
        reason = {
            "supported": "independent_check_complete",
            "inconclusive": "insufficient_evidence",
            "refuted": "new_counterevidence",
        }[validation["verdict"]]
    public = [c.public() for c in candidates]
    if ticket.suggestion:
        # 仅为已经入选且达到最低支持的候选附上待核解释。不得改变排序、取证和判断。
        selected = tuple(columns.values())[ticket.suggestion.index]
        for candidate, entry in zip(candidates, public, strict=True):
            if candidate.feature == selected and entry["kind"] != "coverage":
                entry["suggestion"] = {
                    "alternative": ticket.suggestion.alternative,
                    "status": "unverified",
                }
                break
    return _finish(
        observations,
        ticket,
        public,
        validation,
        reason,
        material=material,
        limitations=limitations,
    )


def previous_incomplete(observations):
    return any(
        obs.result.descriptor.coverage != "complete" for obs in observations.inputs
    )
