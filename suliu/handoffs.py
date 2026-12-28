"""跨端交接。准备、发送前复核与事后查证使用同一组实际身份和依据。"""

from dataclasses import dataclass, replace
from uuid import UUID

from . import ingestion
from .access import Disclosure, approve_result
from .computation.plan import CalculationError
from .context import RequestContext
from .governance.policy import Decision, Exclusive, Target, Use
from .governance.records import Denied, audit, decide_use, recheck, require
from .service import delivery


@dataclass(frozen=True)
class Permit:
    ctx: RequestContext
    use: Use
    decision: Decision
    ancestors: tuple[UUID, ...] = ()

    def review(self, tx):
        return recheck(tx, self.ctx, self.use, self.decision, self.ancestors)


@dataclass(frozen=True)
class Dispatch:
    parts: tuple[tuple[RequestContext, Disclosure], ...]
    permits: tuple[Permit, ...]
    finding: dict | None = None
    revisions: tuple[UUID, ...] = ()
    results: tuple[UUID, ...] = ()
    combinations: tuple = ()

    def review(self, tx, ctx):
        for proof in self.permits:
            proof.review(tx)
        if self.finding:
            from .analytics import review_finding

            review_finding(tx, ctx, self.finding)
        try:
            if self.revisions:
                from .computations import check_active

                check_active(tx, self.revisions)
            if self.results:
                from .materializations import check_available

                check_available(tx, self.results)
        except CalculationError as exc:
            raise Denied(Use("disclose", Target(kind="domain")), str(exc)) from None
        for proof in self.combinations:
            proof.review(tx)


def approval(tx, ctx, action):
    use = Use(action, Target(kind="domain"))
    return Permit(ctx, use, decide_use(tx, ctx, use))


def disclosure(tx, ctx, kind, parts, *, key=None):
    """同一交接的接收方由核实过的身份确定。局部披露审计保留字段与读取依据。"""
    return audit(
        tx,
        ctx,
        Use("disclose", Target(kind="domain")),
        "allowed",
        processing=kind,
        recipient=ctx.identity.response_recipient,
        output=key,
        parts=[str(p) for p in parts],
    )


def inherited(processing):
    return (
        tuple(
            Exclusive.model_validate(rule)
            for part in processing.computed
            for rule in part.proof["exclusive"]
        )
        if processing
        else ()
    )


def choose_alternatives(tx, ctx, rules):
    """按最终接收方检查整次交接，包括经数据集再次对外提供的端。"""
    chosen = {}
    use = Use("disclose", Target(kind="domain"))
    for term in rules:
        if chosen.setdefault(term.scope_key, term.alternative) != term.alternative:
            raise Denied(use, "exclusive_disclosure", visible=True)
    if not delivery.admit_alternatives(tx, ctx.identity, chosen):
        raise Denied(use, "exclusive_disclosure", visible=True)
    return chosen


def reserve_managed(tx, ctx, ref, approvals):
    terms = choose_alternatives(
        tx, ctx, (r for p in approvals for r in inherited(p.processing))
    )
    delivery.reserve_alternatives(tx, ref, ctx.identity, terms)


def coordinates(item, decision, dependencies=None):
    return {
        "role_key": item["role_key"],
        "ordinal": item["ordinal"],
        "disclosure_id": str(decision),
        "dependencies": item["dependencies"] if dependencies is None else dependencies,
    }


def prepare_evidence(tx, ctx, delivery_ref, inputs, *, kind, evidence, supplied=None):
    from .evaluation_inputs import Consumed

    permits = tuple(
        approval(tx, ctx, action) for action in dict.fromkeys(evidence["actions"])
    )
    recipient = ctx.identity.response_recipient
    retained = [item.opened.saved for item in inputs if isinstance(item, Consumed)]
    rules = [
        Exclusive.model_validate(rule)
        for saved in retained
        for rule in saved.evidence["exclusive"]
    ]
    for observed in inputs:
        if not isinstance(observed, Consumed):
            _, prior = observed
            if prior.processing:
                rules.extend(inherited(prior.processing))
    alternatives = choose_alternatives(tx, ctx, rules)
    parts, actual, sources = [], [], []
    # 同角色的多个时间片在交接内连续编号；公开角色仍保存在本次观察依据。
    ordinal = {}
    reviewed = {}
    for observed in inputs:
        if isinstance(observed, Consumed):
            check = observed.opened.approve(tx, observed)
            required = observed.opened.layout.fields
            segments = observed.parts
            positions = observed.positions
        else:
            result, prior = observed
            check = approve_result(
                tx, ctx, result, recipient=recipient, prior=prior, reviewed=reviewed
            )
            required = result.bound.value_paths
            segments = delivery.processed_input(result)
            positions = result.read.positions
        if not check.visible.issuperset(required):
            raise Denied(check.use, "description_required", check.decision.grant_id)
        parts.append((ctx, check))
        delivery.mark_read_positions(segments, positions)
        for item in segments:
            role = item["role_key"]
            item["ordinal"] = ordinal.get(role, 0)
            ordinal[role] = item["ordinal"] + 1
            item["input_scope"]["domain"] = ctx.domain
            sources.append(coordinates(item, check.ref))
            actual.append(item)
    issued = disclosure(tx, ctx, kind, [check.ref for _, check in parts])
    count = evidence["members"]
    supplied = supplied or {
        "key": kind,
        "members": count,
        "coverage": evidence["coverage"],
        "truncated": evidence["truncated"],
    }
    delivery.prepare_outputs(
        tx,
        delivery_ref,
        issued,
        recipient,
        ctx.purpose,
        {"processing": kind, "basis": evidence},
        {
            "members": count,
            "coverage": evidence["coverage"],
            "truncated": evidence["truncated"],
            "provided": [supplied],
        },
        actual,
        [
            {
                "key": supplied["key"],
                "decision": str(issued),
                "supplied": supplied,
                "sources": sources,
            }
        ],
    )
    delivery.reserve_alternatives(tx, delivery_ref, ctx.identity, alternatives)
    return Dispatch(
        tuple(parts),
        permits,
        evidence if kind == "finding" else None,
        results=tuple(saved.ref for saved in retained),
    )


def verify_processed(tx, ctx, ref):
    """只按查证资格打开历史交接，不解析今天的选择，也不返回查询参数。"""
    rows = tx.execute(
        """SELECT DISTINCT a.domain_key,a.target,i.submission_id,i.content_id,i.result_id,r.dataset_id,
            i.model_revision,i.input_scope->>'selection'
        FROM service.delivery_input i JOIN governance.audit a ON a.id=i.read_decision
        LEFT JOIN storage.revision r ON r.id=i.content_id WHERE i.delivery_id=%s""",
        (ref,),
    ).fetchall()
    seen = set()
    for domain, target, submission, content, result, dataset, revision, chosen in rows:
        local = replace(ctx, domain=domain)
        ancestors, binding = (), None
        if submission:
            identity = Target(kind="submission", ref=submission)
            ancestors, binding = ingestion.submission_origins(
                tx, ingestion.domain_of(local), [submission]
            )[submission]
        elif result:
            from .materializations import check_history

            if (domain, result) not in seen:
                check_history(tx, local, result)
                seen.add((domain, result))
            continue
        else:
            identity = (
                Target(kind="dataset", ref=dataset)
                if chosen
                else Target(kind="content", ref=content)
            )
            ancestors = (dataset, revision)
        if (domain, identity) not in seen:
            require(
                tx,
                local,
                Use("verify_delivery", identity, binding_revision=binding),
                ancestors=ancestors,
            )
            seen.add((domain, identity))
    if not rows:
        calculation = tx.execute(
            "SELECT calculation_id FROM service.handoff WHERE id=%s", (ref,)
        ).fetchone()[0]
        if calculation:
            require(tx, ctx, Use("call", Target(kind="calculation", ref=calculation)))
        else:
            require(tx, ctx, Use("evaluate", Target(kind="domain")))
