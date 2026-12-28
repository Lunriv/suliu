"""主动分析的低成本入口。一个确定切面只维护一份有计量依据的画像。"""

from dataclasses import dataclass
from uuid import UUID

from . import analytics, materializations, storage
from . import analytics_exploration as exploration
from .analysis.exploration import features
from .analysis.profiles import PROFILE_VERSION, questions, summarize
from .analytics_io import Observation, authorize, document, prepare
from .analytics_results import (
    PreparedResult,
    ResultRequest,
    RetainedObservation,
    project_result,
)
from .computation.plan import CalculationError, ResultBasis, bind_slice
from .governance.records import authorized_transaction
from .sources import Sources


@dataclass(frozen=True)
class Profile:
    ref: UUID
    work: UUID
    summary: dict
    locations: tuple[dict[UUID, list[int]], ...] = ()

    def public(self, item, reused):
        return {
            "profileRef": self.ref,
            "workRef": self.work,
            "methodVersion": PROFILE_VERSION,
            "input": document(item),
            "reused": reused,
            **{
                k: self.summary[k]
                for k in ("members", "coverage", "truncated", "fields")
            },
        }

    def observation(self, pending):
        """复用仅使用原贡献位置和当前读取决定，不能声称本次触及原物理副本。"""
        fixed = pending.fixed
        slots = (
            len(fixed.selections) if isinstance(fixed, storage.CompositeSlice) else 1
        )
        read = storage.ReadBasis(
            fixed,
            self.summary["truncated"],
            tuple(self.summary.get("positions", fixed.positions)),
            {},
            self.locations or tuple({} for _ in range(slots)),
        )
        if isinstance(pending, PreparedResult):
            return RetainedObservation(
                pending.item,
                pending.descriptor,
                read,
                pending.opened.entered(read),
                pending.plan,
                pending.prior,
            )
        bound = bind_slice(pending.plan, fixed, pending.item.role, 0)
        descriptor = bound.descriptor.model_copy(
            update={"coverage": self.summary["coverage"]}
        )
        return Observation(
            pending.item, ResultBasis(bound, descriptor, read), pending.prior
        )


def _schedules(observed, body):
    tx, ctx, sources = observed.tx, observed.ctx, observed.sources
    decision = authorize(tx, ctx, "explore")
    authorize(tx, ctx, "analyze")
    item = body.inputs[0]
    if isinstance(item, ResultRequest):
        if body.reference:
            raise CalculationError("incompatible_input")
        identified, p = materializations.identify_result(tx, ctx, item.target.ref)
        model = identified.descriptor
        allowed = (
            p.project & p.describe & p.disclose
            if p.recipient == ctx.identity.response_recipient
            else frozenset()
        )
    else:
        model, allowed, identified = exploration.metadata(tx, sources, item)
    choices = features(model, allowed, body.paths, profile=True)
    if not choices:
        return "no_eligible_fields"
    if len(choices) > tx.settings.max_members:
        raise CalculationError("input_limit")
    columns = {f"f{i}": f for i, f in enumerate(choices)}
    fields = {key: field.path for key, field in columns.items()}
    project = project_result if isinstance(item, ResultRequest) else prepare
    current = project(tx, sources, item, fields, identified=identified)
    inputs = [current]
    if body.reference:
        prior = (
            current
            if body.reference == item
            else prepare(tx, sources, body.reference, fields)
        )
        exploration.check_reference(current, prior)
        inputs.append(prior)
    schedules = []
    for pending in inputs:
        proof = pending.prior.processing
        if proof and any(part.size is None for part in proof.computed):
            return "materialized_slice_required"
        definition = {
            "features": [{"path": list(f.path), "kind": f.kind} for f in choices],
            "coverage": pending.fixed.coverage,
        }
        schedules.append(
            exploration.Schedule(
                decision,
                definition,
                (pending,),
                columns=columns,
                version=PROFILE_VERSION,
            )
        )
    return schedules


def _stored(tx, bases):
    # 两个输入共一次按既有唯一键查询。画像跟随观察凭据，不另设可用状态。
    return {
        scope: Profile(ref, work, summary)
        for scope, ref, work, summary in tx.execute(
            """SELECT e.scope_key,e.id,e.work_id,e.observations->'profile'
               FROM analytics.exploration e
               JOIN unnest(%s::text[],%s::text[]) q(question,scope)
                 ON (e.question_key,e.scope_key)=(q.question,q.scope)
               WHERE e.state='observed'""",
            ([b.question for b in bases], [b.scope for b in bases]),
        )
    }


def _publish(observed, body, schedules, bases, stored, spent, issue):
    profiles = [stored[b.scope] for b in bases]
    current = profiles[0]
    prior = profiles[1] if body.reference else None
    candidates, limits = questions(
        current.summary,
        prior.summary if prior else None,
        body.minimum_support,
        min(body.max_candidates, observed.tx.settings.max_members),
    )
    actual = {}
    views = []
    for schedule, profile in zip(schedules, profiles, strict=True):
        (pending,) = schedule.plans
        if pending.key not in actual:
            actual[pending.key] = observed.used.get(pending.key) or profile.observation(
                pending
            )
        views.append(profile.public(pending.item, profile.work not in spent))
    response = {
        "state": "observed",
        "reason": "profile_ready",
        "reopen": "new_slice_or_method",
        "current": views[0],
        **({"reference": views[1]} if prior else {}),
        "cost": _cost(spent),
        "workRefs": list(spent),
        "questions": candidates,
        "limitations": limits,
    }
    evidence = {
        "actions": ["explore", "analyze"],
        "method": PROFILE_VERSION,
        "members": sum(len(p.summary["fields"]) for p in profiles),
        "profiles": [
            {
                "profileRef": str(v["profileRef"]),
                "workRef": str(v["workRef"]),
                "reused": v["reused"],
            }
            for v in views
        ],
        "outputs": candidates,
    }
    return issue(observed.tx, list(actual.values()), response, evidence)


def _cost(spent):
    return {
        k: sum(c[k] for c in spent.values()) for k in ("observations", "evaluations")
    }


def profile(db, ctx, body, issue):
    """按切面独立预留，先确认两端兼容。额度不足时已完成的部分可供下次复用。"""
    spent = {}
    ticket = None
    expected = None
    while True:
        try:
            with authorized_transaction(db, ctx) as tx:
                observed = analytics.Observations(tx, Sources(db, ctx))
                if ticket and not exploration.acquire(tx, ticket):
                    raise CalculationError("version_conflict")
                plans = _schedules(observed, body)
                if isinstance(plans, str):
                    if ticket:
                        raise CalculationError("version_conflict")
                    return {
                        "state": "stopped",
                        "reason": plans,
                        "reopen": "retained_result"
                        if plans == "materialized_slice_required"
                        else "eligible_definition",
                        "cost": _cost(spent),
                    }
                bases = [p.reservation(ctx, tx.settings.max_members) for p in plans]
                if expected is not None and expected != bases:
                    raise CalculationError("version_conflict")
                expected = bases
                if not ticket:
                    stored = _stored(tx, {b.scope: b for b in bases}.values())
                else:
                    plan = plans[bases.index(ticket.reservation)]
                    result = observed.read(plan.plans[0])
                    summary = summarize(result, plan.columns)
                    if result.read.positions != tuple(result.read.slice.positions):
                        summary["positions"] = result.read.positions
                    spent[ticket.work] = exploration.complete(
                        observed, ticket, "profile_ready", {"profile": summary}
                    )
                    stored[ticket.reservation.scope] = Profile(
                        ticket.ref, ticket.work, summary, result.read.locations
                    )
                missing = next(
                    (
                        p
                        for p, b in zip(plans, bases, strict=True)
                        if b.scope not in stored
                    ),
                    None,
                )
                if not missing:
                    return _publish(observed, body, plans, bases, stored, spent, issue)
                next_ticket = exploration.admit(observed, missing)
                if not isinstance(next_ticket, exploration.Ticket):
                    return {
                        "state": next_ticket["state"],
                        "reason": next_ticket["reason"],
                        "reopen": next_ticket["reopen"],
                        "cost": _cost(spent),
                        "workRefs": list(spent),
                        "explorationRef": next_ticket.get("explorationRef"),
                    }
        except Exception:
            if ticket:
                with db.transaction() as tx:
                    exploration.interrupted(tx, observed, ticket)
            raise
        ticket = next_ticket
