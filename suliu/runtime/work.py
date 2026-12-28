"""任务按委托查证，运行按端确认。锁只覆盖正在认领或写入的那次运行。"""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from ..context import Identity, RequestContext
from . import RuntimeConflict
from .accounting import BudgetError, reserve, settle


def _owner(ctx):
    return Jsonb(asdict(ctx.identity)), ctx.domain, ctx.purpose, list(ctx.scope)


_OWNER = (
    "t.identity_context=%s AND t.domain_key=%s AND t.purpose=%s AND t.scope=%s::text[]"
)


def find_task(tx, ctx, action, key):
    row = tx.execute(
        """SELECT t.id,t.intent_digest FROM runtime.task t WHERE """
        + _OWNER
        + " AND t.action=%s AND t.work_key=%s",
        (*_owner(ctx), action, key),
    ).fetchone()
    if not row:
        raise RuntimeConflict("not_found")
    return row


def register(tx, ctx, action, key, digest, decision):
    row = tx.execute(
        """INSERT INTO runtime.task
             (identity_context,domain_key,purpose,scope,action,work_key,intent_digest,decision_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT DO NOTHING RETURNING id""",
        (*_owner(ctx), action, key, digest, decision),
    ).fetchone()
    if row:
        return row[0], True
    task, original = find_task(tx, ctx, action, key)
    if original != digest:
        raise RuntimeConflict("intent_conflict")
    return task, False


def restore_context(tx, task):
    row = tx.execute(
        "SELECT identity_context,domain_key,purpose,scope FROM runtime.task WHERE id=%s",
        (task,),
    ).fetchone()
    if not row:
        raise RuntimeConflict("not_found")
    identity, domain, purpose, scope = row
    return RequestContext(
        Identity(**identity), uuid4().hex, domain, purpose, tuple(scope)
    )


def begin(
    tx, task, number, specification, virtual_inputs, ports, expires, deadline, decision
):
    row = tx.execute(
        """INSERT INTO runtime.run
            (task_id,number,specification,virtual_inputs,ports,expires_at,deadline,decision_id)
           SELECT %s,%s,%s,%s,%s,%s,%s,%s
           WHERE least(%s::timestamptz,%s::timestamptz)>clock_timestamp()
           RETURNING id""",
        (
            task,
            number,
            Jsonb(specification),
            Jsonb(virtual_inputs),
            ports,
            expires,
            deadline,
            decision,
            expires,
            deadline,
        ),
    ).fetchone()
    if not row:
        raise RuntimeConflict("deadline_elapsed")
    return row[0]


def prior_run(tx, ctx, task, expected, *, preview=False):
    row = tx.execute(
        "SELECT action FROM runtime.task t WHERE t.id=%s AND "
        + _OWNER
        + ("" if preview else " FOR UPDATE"),
        (task, *_owner(ctx)),
    ).fetchone()
    if not row:
        raise RuntimeConflict("not_found")
    run, number, spec, virtual, finished = tx.execute(
        """SELECT id,number,specification,virtual_inputs,finished_at FROM runtime.run
           WHERE task_id=%s ORDER BY number DESC LIMIT 1""",
        (task,),
    ).fetchone()
    if run != expected or not finished:
        raise RuntimeConflict("run_conflict")
    return row[0], number, spec, virtual


def confirmed_port(tx, ctx, run, port):
    """复算只使用该次运行的确定请求。复用端也沿用该次受理时的切面。"""
    row = tx.execute(
        """SELECT r.specification,r.virtual_inputs
           FROM runtime.run r JOIN runtime.task t ON t.id=r.task_id
           JOIN runtime.run_output o ON o.run_id=r.id
           WHERE r.id=%s AND o.port=%s AND t.action='maintain' AND """
        + _OWNER,
        (run, port, *_owner(ctx)),
    ).fetchone()
    if not row:
        raise RuntimeConflict("not_found")
    return row


def history(tx, ctx, task, before, limit):
    """按本任务的固定序号向前翻页。计量由尝试归集，不能与输出或预算分摊行相乘。"""
    rows = tx.execute(
        """SELECT r.id,r.number,r.status,r.registered_at,r.finished_at,cardinality(r.ports),
                  o.done,o.reused,a.attempts,a.usage
           FROM runtime.task t
           LEFT JOIN LATERAL (
               SELECT id,number,status,registered_at,finished_at,ports FROM runtime.run
               WHERE task_id=t.id AND (%s::bigint IS NULL OR number<%s)
               ORDER BY number DESC LIMIT %s
           ) r ON TRUE
           CROSS JOIN LATERAL (
               SELECT count(*) AS done,count(origin_run) AS reused
               FROM runtime.run_output WHERE run_id=r.id
           ) o
           CROSS JOIN LATERAL (
               WITH attempts AS (SELECT id FROM runtime.attempt WHERE run_id=r.id)
               SELECT (SELECT count(*) FROM attempts) AS attempts,
                      jsonb_agg(to_jsonb(totals) ORDER BY totals.unit) AS usage
               FROM (
                 SELECT u.unit,sum(u.reserved)::text AS reserved,
                        coalesce(sum(u.actual),0)::text AS actual,
                        count(*) FILTER (WHERE u.actual IS NULL) AS pending
                 FROM attempts a JOIN runtime.usage u ON u.work_id=a.id GROUP BY u.unit
               ) totals
           ) a
           WHERE t.id=%s AND """
        + _OWNER
        + " ORDER BY r.number DESC",
        (before, before, limit + 1, task, *_owner(ctx)),
    ).fetchall()
    if not rows:
        raise RuntimeConflict("not_found")
    return {
        "items": [
            {
                "runRef": ref,
                "runNumber": number,
                "status": status,
                "registeredAt": started,
                "finishedAt": ended,
                "portCount": size,
                "confirmed": done,
                "reused": reused,
                "attempts": attempts,
                "usage": charges or [],
            }
            for ref, number, status, started, ended, size, done, reused, attempts, charges in rows[
                :limit
            ]
            if ref
        ],
        "nextBefore": rows[limit - 1][1] if len(rows) > limit else None,
    }


def ticket(tx, ctx, task, run=None):
    row = tx.execute(
        """SELECT t.id,t.action,t.accepted_at,r.id,r.number,r.status
           FROM runtime.task t JOIN runtime.run r ON r.task_id=t.id
           WHERE t.id=%s AND (%s::uuid IS NULL OR r.id=%s) AND """
        + _OWNER
        + " ORDER BY r.number DESC LIMIT 1",
        (task, run, run, *_owner(ctx)),
    ).fetchone()
    if not row:
        raise RuntimeConflict("not_found")
    return {
        "taskRef": row[0],
        "action": row[1],
        "acceptedAt": row[2],
        "runRef": row[3],
        "runNumber": row[4],
        "status": row[5],
    }


@dataclass(frozen=True)
class Claim:
    run: UUID
    attempt: UUID
    port: str
    action: str
    specification: dict
    virtual_inputs: dict
    expires: datetime
    deadline: datetime | None
    metered: bool = False


@dataclass(frozen=True)
class Deferred:
    pending: Claim
    reason: str


def _stop(tx, run, status, reason=None):
    tx.execute(
        """UPDATE runtime.run SET status=%s,reason=%s,
             finished_at=CASE WHEN %s THEN NULL ELSE clock_timestamp() END
           WHERE id=%s""",
        (status, reason, status == "deferred", run),
    )


def _finish_attempt(tx, ctx, attempt, outcome, charged=None):
    dispatched, metered = tx.execute(
        """UPDATE runtime.attempt SET outcome=%s,finished_at=clock_timestamp()
           WHERE id=%s AND finished_at IS NULL
           RETURNING dispatched_at,EXISTS(SELECT FROM runtime.meter WHERE work_id=%s)""",
        (outcome, attempt, attempt),
    ).fetchone()
    if metered and (charged is not None or dispatched is None):
        settle(tx, ctx, attempt, {"evaluations": Decimal(int(bool(charged)))}, outcome)


def _check_stop(tx, ctx, run, attempt):
    cancelled, expired = tx.execute(
        """SELECT EXISTS (SELECT FROM runtime.cancellation WHERE run_id=r.id),
                  least(r.deadline,r.expires_at)<=clock_timestamp()
           FROM runtime.run r WHERE r.id=%s""",
        (run,),
    ).fetchone()
    if not (cancelled or expired):
        return False
    status = "cancelled" if cancelled else "expired"
    if attempt:
        _finish_attempt(tx, ctx, attempt, status)
    _stop(tx, run, status)
    return True


def cancel(tx, ctx, task, run, basis, decision):
    current = ticket(tx, ctx, task, run)
    if current["status"] in ("queued", "running", "deferred"):
        tx.execute(
            """INSERT INTO runtime.cancellation (run_id,basis,decision_id)
               VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
            (run, basis, decision),
        )
        # 已开始的端可先提交。执行者在下一端之前也会重新检查取消事实。
        locked = tx.execute(
            """SELECT id FROM runtime.run WHERE id=%s AND finished_at IS NULL
               FOR NO KEY UPDATE SKIP LOCKED""",
            (run,),
        ).fetchone()
        if locked:
            _check_stop(tx, ctx, run, _active(tx, run))
    requested = tx.execute(
        "SELECT requested_at FROM runtime.cancellation WHERE run_id=%s", (run,)
    ).fetchone()
    current = ticket(tx, ctx, task, run)
    return current | {
        "requestedAt": requested[0] if requested else None,
        "stopped": current["status"] == "cancelled",
    }


def _active(tx, run, *, undispatched=False):
    row = tx.execute(
        """SELECT id FROM runtime.attempt WHERE run_id=%s AND finished_at IS NULL
           AND (NOT %s OR dispatched_at IS NULL)""",
        (run, undispatched),
    ).fetchone()
    return row[0] if row else None


def claim(tx, ctx, task, run) -> Claim | Deferred | None:
    row = tx.execute(
        """SELECT r.ports,r.specification,r.virtual_inputs,r.expires_at,r.deadline,t.action
           FROM runtime.run r JOIN runtime.task t ON t.id=r.task_id
           WHERE r.id=%s AND t.id=%s AND r.finished_at IS NULL AND """
        + _OWNER
        + " FOR NO KEY UPDATE OF r",
        (run, task, *_owner(ctx)),
    ).fetchone()
    if not row:
        return None
    active = tx.execute(
        """SELECT a.id, a.dispatched_at, m.work_id IS NOT NULL
           FROM runtime.attempt a LEFT JOIN runtime.meter m ON m.work_id=a.id
           WHERE a.run_id=%s AND a.finished_at IS NULL""",
        (run,),
    ).fetchone()
    attempt = active[0] if active else None
    if _check_stop(tx, ctx, run, attempt):
        return None
    if active and active[1] is not None:
        # 已取得运行锁，前次执行已离开事务，但没有完成凭据。新一次须另取额度。
        _finish_attempt(tx, ctx, attempt, "interrupted")
        attempt = None
    ports, spec, virtual, expires, deadline, action = row
    done = {
        r[0]
        for r in tx.execute(
            "SELECT port FROM runtime.attempt WHERE run_id=%s AND outcome<>'interrupted'",
            (run,),
        )
    }
    port = next(p for p in ports if p not in done)
    pending = Claim(
        run, attempt or uuid4(), port, action, spec, virtual, expires, deadline
    )
    if attempt:
        return replace(pending, metered=active[2])
    # 未开通计量的普通计算不创建账目。已开通的责任范围到期后需续额。
    metered = tx.execute(
        """SELECT EXISTS(SELECT FROM runtime.budget
           WHERE organization=%s AND domain_key=%s AND purpose=%s
             AND (subject IS NULL OR subject=%s)
             AND work_kind='evaluation' AND unit='evaluations'
             AND starts_at<=statement_timestamp())""",
        (ctx.identity.organization, ctx.domain, ctx.purpose, ctx.identity.subject),
    ).fetchone()[0]
    if metered:
        try:
            # 未取得额度须释放额度行，再决定是否可直接复用。
            with tx.savepoint():
                reserve(
                    tx,
                    ctx,
                    pending.attempt,
                    {"evaluations": Decimal(1)},
                    purpose_kind="evaluation",
                )
        except BudgetError as exc:
            if str(exc) not in ("budget_exhausted", "budget_missing"):
                raise
            return Deferred(pending, str(exc))
    _start(tx, pending)
    return replace(pending, metered=metered)


def _start(tx, claim):
    tx.execute(
        """INSERT INTO runtime.attempt (id,run_id,port,number)
           SELECT %s,%s,%s,coalesce(max(number),0)+1 FROM runtime.attempt
           WHERE run_id=%s""",
        (claim.attempt, claim.run, claim.port, claim.run),
    )
    tx.execute(
        "UPDATE runtime.run SET status='running',reason=NULL WHERE id=%s", (claim.run,)
    )


def reuse_or_defer(tx, ctx, blocked, prior):
    """费用不足时只能引用已经证实的产出。没有执行资格的尝试不能流出本事务。"""
    pending = blocked.pending
    if _check_stop(tx, ctx, pending.run, None):
        return False
    if not prior:
        _stop(tx, pending.run, "deferred", blocked.reason)
        return False
    _start(tx, pending)
    return succeed(tx, ctx, pending, *prior)


def acquire(tx, ctx, claim, *, started=False):
    locked = tx.execute(
        """SELECT r.id FROM runtime.run r JOIN runtime.task t ON t.id=r.task_id
           WHERE r.id=%s AND r.finished_at IS NULL AND """
        + _OWNER
        + " FOR NO KEY UPDATE OF r",
        (claim.run, *_owner(ctx)),
    ).fetchone()
    return bool(
        locked
        and _active(tx, claim.run, undispatched=not started) == claim.attempt
        and not _check_stop(tx, ctx, claim.run, claim.attempt)
    )


def dispatch(tx, claim):
    return (
        tx.execute(
            """UPDATE runtime.attempt SET dispatched_at=clock_timestamp()
           WHERE id=%s AND dispatched_at IS NULL AND finished_at IS NULL
           RETURNING id""",
            (claim.attempt,),
        ).fetchone()
        is not None
    )


def succeed(tx, ctx, claim, result, origin):
    tx.execute(
        """INSERT INTO runtime.run_output (run_id,port,result_ref,attempt_id,origin_run)
           VALUES (%s,%s,%s,%s,%s)""",
        (claim.run, claim.port, result, claim.attempt, origin),
    )
    _finish_attempt(
        tx, ctx, claim.attempt, "reused" if origin else "produced", origin is None
    )
    return _continue(tx, ctx, claim)


def _continue(tx, ctx, claim):
    done, failure = tx.execute(
        """SELECT count(DISTINCT a.port)=cardinality(r.ports),
                  (array_agg(a.outcome ORDER BY a.number) FILTER (WHERE o.attempt_id IS NULL))[1]
           FROM runtime.run r JOIN runtime.attempt a ON r.id=a.run_id
           LEFT JOIN runtime.run_output o ON o.run_id=r.id AND o.port=a.port
           WHERE r.id=%s AND a.outcome<>'interrupted' GROUP BY r.id""",
        (claim.run,),
    ).fetchone()
    if done:
        _stop(tx, claim.run, "failed" if failure else "completed", failure)
    return not done and not _check_stop(tx, ctx, claim.run, None)


def fail(tx, ctx, claim, reason, started, *, independent=False):
    _finish_attempt(tx, ctx, claim.attempt, reason, started)
    if independent:
        return _continue(tx, ctx, claim)
    _stop(
        tx, claim.run, "expired" if reason == "deadline_elapsed" else "failed", reason
    )
    return False


def decline(tx, ctx, task, run):
    row = tx.execute(
        """SELECT r.id FROM runtime.run r JOIN runtime.task t ON t.id=r.task_id
           WHERE r.id=%s AND t.id=%s AND r.finished_at IS NULL AND """
        + _OWNER
        + " FOR NO KEY UPDATE OF r",
        (run, task, *_owner(ctx)),
    ).fetchone()
    if row:
        if attempt := _active(tx, run):
            _finish_attempt(tx, ctx, attempt, "authority_changed")
        _stop(tx, run, "failed", "authority_changed")


def status(tx, ctx, *, task=None, run=None, selected_port=None):
    if not (task or run):
        raise RuntimeConflict("not_found")
    row = tx.execute(
        """SELECT t.id,t.action,t.accepted_at,r.id,r.number,r.status,r.reason,
                  r.ports,r.registered_at,r.finished_at,r.expires_at,r.deadline,c.requested_at
           FROM runtime.task t JOIN runtime.run r ON r.task_id=t.id
           LEFT JOIN runtime.cancellation c ON c.run_id=r.id
           WHERE (%s::uuid IS NULL OR t.id=%s) AND (%s::uuid IS NULL OR r.id=%s) AND """
        + _OWNER
        + " ORDER BY r.number DESC LIMIT 1",
        (task, task, run, run, *_owner(ctx)),
    ).fetchone()
    if not row or selected_port is not None and selected_port not in row[7]:
        raise RuntimeConflict("not_found")
    run = row[3]
    output = {
        port: (ref, origin, expires, selection, closed, expired)
        for port, ref, origin, expires, selection, closed, expired in tx.execute(
            """SELECT o.port,o.result_ref,o.origin_run,r.expires_at,r.selection_ref,
                      r.closed_by IS NOT NULL,r.expires_at<=statement_timestamp()
               FROM runtime.run_output o JOIN computation.result r ON r.ref=o.result_ref
               JOIN runtime.attempt a ON a.id=o.attempt_id
               WHERE o.run_id=%s AND (%s::text IS NULL OR o.port=%s) ORDER BY a.number""",
            (run, selected_port, selected_port),
        )
    }
    ports = row[7] if selected_port is None else (selected_port,)
    progress = {
        "taskRef": row[0],
        "action": row[1],
        "acceptedAt": row[2],
        "runRef": run,
        "runNumber": row[4],
        "status": row[5],
        "remaining": [port for port in ports if port not in output],
    }
    if selected_port is not None:
        return progress, output
    attempts = [
        {
            "attemptRef": ref,
            "port": port,
            "claimedAt": claimed,
            "finishedAt": finished,
            "outcome": outcome,
            "unit": unit,
            "reserved": reserved,
            "actual": used,
        }
        for ref, port, claimed, finished, outcome, unit, reserved, used in tx.execute(
            """SELECT a.id,a.port,a.claimed_at,a.finished_at,a.outcome,u.unit,u.reserved,u.actual
               FROM runtime.attempt a LEFT JOIN runtime.usage u ON u.work_id=a.id
               WHERE a.run_id=%s ORDER BY a.number""",
            (run,),
        )
    ]
    return progress | {
        "reason": row[6],
        "registeredAt": row[8],
        "finishedAt": row[9],
        "expiresAt": row[10],
        "deadline": row[11],
        "requestedAt": row[12],
        "attempts": attempts,
    }, output
