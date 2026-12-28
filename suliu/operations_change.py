"""内部改进 C。对照已证的提供与实际选择，评审本身从不替代发布或停供。"""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from uuid import UUID

from psycopg.types.json import Jsonb

from . import queries
from .governance.policy import Target, Use
from .governance.records import authorized_transaction, require
from .runtime import RuntimeConflict
from .runtime.review import Measure, compare, summarize
from .service import releases

_REVIEW = Use("review_change", Target(kind="domain"))


@dataclass(frozen=True)
class Trial:
    selection: UUID
    release: UUID
    number: int
    started: datetime
    finished: datetime
    workload: list
    measured: dict


def _measure(tx, ctx, refs):
    """同一组使用同一次正式选择。实际输入、过滤依据、输出范围、精度和重数按项比较。"""
    workload = []
    samples = []
    selections = set()
    starts = []
    ends = []
    for ref in refs:
        detail = queries.verify_in(tx, ctx, ref)
        if (
            not detail.get("supplySelection")
            or detail["observation"] != "complete"
            or detail["coverage"] != "complete"
            or detail.get("file")
            or detail["truncated"]
        ):
            raise RuntimeConflict("trial_not_proven")
        row = tx.execute(
            """SELECT s.id,s.release_id,s.number,h.authorized_at,d.confirmed_at,
                      (extract(epoch FROM d.confirmed_at-h.authorized_at)*1000000)::bigint,d.body_bytes,
                      s.target_kind,s.target_id,s.scope_key,h.query_basis,h.output_basis,
                      x.partition_key,x.position=0,
                      (SELECT jsonb_agg(jsonb_build_array(i.role_key,i.ordinal,i.port,i.content_id,
                             i.model_revision,i.mapping_revision,i.dependencies,
                             i.input_scope-'physical'-'carriers',a.grant_id,a.details->'predicate')
                         ORDER BY i.role_key,i.ordinal)
                       FROM service.delivery_input i JOIN governance.audit a ON a.id=i.read_decision
                       WHERE i.delivery_id=h.id)
               FROM service.handoff h JOIN service.delivery d ON d.id=h.id
               JOIN service.selection s ON s.id=h.selection_id
               LEFT JOIN service.exchange_progress x ON x.delivery_id=h.id
               WHERE h.id=%s""",
            (ref,),
        ).fetchone()
        if not row or row[5] < 0:
            raise RuntimeConflict("trial_not_proven")
        selections.add(row[:3])
        starts.append(row[3])
        ends.append(row[4])
        samples.append(Measure(detail["providedMembers"], row[5], row[6]))
        workload.append(row[7:])
    if len(selections) != 1:
        raise RuntimeConflict("trial_not_comparable")
    return Trial(
        *selections.pop(), min(starts), max(ends), workload, summarize(samples)
    )


def _samples(tx, ref, phase, refs):
    inserted = tx.execute(
        """INSERT INTO runtime.change_sample(change_id,phase,ordinal,delivery_id)
           SELECT %s,%s,n-1,d.id FROM unnest(%s::uuid[]) WITH ORDINALITY u(delivery,n)
           JOIN service.delivery d ON d.id=u.delivery""",
        (ref, phase, list(refs)),
    )
    if inserted.rowcount != len(refs):
        raise RuntimeConflict("not_found")


def propose(db, ctx, body, confirm):
    with authorized_transaction(db, ctx) as tx:
        decision = require(tx, ctx, _REVIEW)
        ref = tx.execute(
            """INSERT INTO runtime.change_review
                 (objective,ceiling,observation_ms,basis,limitations,decision_id)
               VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
            (
                body.objective,
                body.ceiling,
                body.observation_ms,
                body.basis,
                list(body.limitations),
                decision,
            ),
        ).fetchone()[0]
        _samples(tx, ref, "baseline", body.baseline)
        _samples(tx, ref, "candidate", body.candidate)
        return confirm(_review(tx, ctx, ref))


def _choice(tx, action, choice, baseline, candidate, adopted):
    row = tx.execute(
        """SELECT s.release_id,s.number,EXISTS(
               SELECT FROM service.supply_stop z WHERE z.selection_id=s.id
           ) AND NOT EXISTS (
               SELECT FROM service.supply_head h WHERE h.release_id=s.release_id AND h.active
           ) FROM service.selection s WHERE s.id=%s AND s.release_id=ANY(%s::uuid[]) FOR SHARE""",
        (choice, [baseline.release, candidate.release]),
    ).fetchone()
    if not row:
        raise RuntimeConflict("choice_unproven")
    release, number, stopped = row
    if action == "exit":
        if choice == (adopted or candidate.selection) and stopped:
            return
        valid = release == baseline.release and number > candidate.number
    else:
        valid = release == candidate.release and number >= candidate.number
    if not valid or not releases.can_send(tx, choice, False):
        raise RuntimeConflict("choice_unproven")


def _review(tx, ctx, ref, body=None, decision=None):
    row = tx.execute(
        """SELECT r.objective,r.ceiling,r.observation_ms,r.limitations,r.created_at
           FROM runtime.change_review r JOIN governance.audit a ON a.id=r.decision_id
           WHERE r.id=%s AND a.identity_context=%s AND a.domain_key=%s AND a.purpose=%s"""
        + (" FOR UPDATE OF r" if body else ""),
        (ref, Jsonb(asdict(ctx.identity)), ctx.domain, ctx.purpose),
    ).fetchone()
    if not row:
        raise RuntimeConflict("not_found")
    objective, ceiling, period, limits, created = row
    samples = dict(
        tx.execute(
            """SELECT phase,array_agg(delivery_id ORDER BY ordinal)
           FROM runtime.change_sample WHERE change_id=%s GROUP BY phase""",
            (ref,),
        ).fetchall()
    )
    baseline = _measure(tx, ctx, samples["baseline"])
    candidate = _measure(tx, ctx, samples["candidate"])
    if (
        baseline.workload != candidate.workload
        or baseline.finished > candidate.started
        or baseline.number >= candidate.number
        or baseline.release == candidate.release
    ):
        raise RuntimeConflict("trial_not_comparable")
    finding = compare(baseline.measured, candidate.measured, objective, ceiling)
    decisions = {
        action: (choice, at)
        for action, choice, at in tx.execute(
            "SELECT action,selection_id,reviewed_at FROM runtime.change_decision WHERE change_id=%s",
            (ref,),
        )
    }
    observed = None
    if "observation" in samples:
        observed = _measure(tx, ctx, samples["observation"])
    if body:
        if body.action in decisions or "exit" in decisions:
            raise RuntimeConflict("review_conflict")
        choice = body.selection
        if body.action == "adopt" and finding in ("regressed", "above_limit"):
            raise RuntimeConflict("trial_failed")
        if body.action == "observe":
            if "adopt" not in decisions:
                raise RuntimeConflict("adoption_unproven")
            choice, adopted = decisions["adopt"]
            observed = _measure(tx, ctx, body.observations)
            if observed.workload != candidate.workload or observed.selection != choice:
                raise RuntimeConflict("trial_not_comparable")
            if (
                observed.started < adopted
                or (observed.finished - adopted) // timedelta(milliseconds=1) < period
            ):
                raise RuntimeConflict("observation_incomplete")
            _samples(tx, ref, "observation", body.observations)
        actual = decisions["adopt"][0] if "adopt" in decisions else None
        _choice(tx, body.action, choice, baseline, candidate, actual)
        at = tx.execute(
            """INSERT INTO runtime.change_decision
                (change_id,action,selection_id,decision_id,basis)
               VALUES (%s,%s,%s,%s,%s) RETURNING reviewed_at""",
            (ref, body.action, choice, decision, body.basis),
        ).fetchone()[0]
        decisions[body.action] = (choice, at)
    after = (
        compare(baseline.measured, observed.measured, objective, ceiling)
        if observed
        else None
    )
    if "exit" in decisions:
        state = "exited"
    elif after:
        state = "closed" if after in ("unchanged", "improved") else "exit_required"
    elif "adopt" in decisions:
        state = "observing"
    elif finding in ("regressed", "above_limit"):
        state = "exit_required"
    else:
        state = "reviewed"
    return {
        "changeRef": ref,
        "createdAt": created,
        "objective": objective,
        "ceiling": ceiling,
        "exitResponsible": ctx.identity.subject,
        "observationMs": period,
        "limitations": limits,
        "status": state,
        "baseline": baseline.measured,
        "candidate": candidate.measured,
        "finding": finding,
        "observation": observed.measured if observed else None,
        "after": after,
        "decisions": [
            {"action": action, "selection": choice, "reviewedAt": at}
            for action, (choice, at) in sorted(decisions.items(), key=lambda v: v[1][1])
        ],
    }


def review(db, ctx, ref, confirm, body=None):
    with authorized_transaction(db, ctx) as tx:
        decision = require(tx, ctx, _REVIEW)
        return confirm(_review(tx, ctx, ref, body, decision))
