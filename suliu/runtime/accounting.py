"""同一工作只结算一次。所有适用额度按固定次序共同核准，未知实耗保留原占用。"""

from dataclasses import asdict
from decimal import Decimal
from uuid import UUID

from psycopg.errors import LockNotAvailable
from psycopg.types.json import Jsonb

from ..context import RequestContext
from ..database import Session
from . import RuntimeConflict


class BudgetError(RuntimeConflict):
    pass


def _scope(ctx):
    return ctx.identity.organization, ctx.domain, ctx.purpose


def _owner(ctx):
    return Jsonb(asdict(ctx.identity)), ctx.domain, ctx.purpose, list(ctx.scope)


def budget_details(tx, ctx, ref):
    row = tx.execute(
        """SELECT work_kind,unit,subject,starts_at,ends_at,revision,ceiling,
                  max_concurrency,settled,pending,available
           FROM runtime.balance
           WHERE id=%s AND organization=%s AND domain_key=%s AND purpose=%s""",
        (ref, *_scope(ctx)),
    ).fetchone()
    if not row:
        raise BudgetError("not_found")
    return {
        "budgetRef": ref,
        "kind": row[0],
        "unit": row[1],
        "subject": row[2],
        "startsAt": row[3],
        "endsAt": row[4],
        "revision": row[5],
        "ceiling": row[6],
        "maxConcurrency": row[7],
        "settled": row[8],
        "pending": row[9],
        "available": row[10],
    }


def issue_budget(tx, ctx, decision, terms, ref=None):
    if not _valid_amount(terms.ceiling):
        raise BudgetError("invalid_usage")
    if ref is None:
        row = tx.execute(
            """INSERT INTO runtime.budget
                (organization,domain_key,purpose,work_kind,unit,subject,starts_at,ends_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT DO NOTHING RETURNING id""",
            (
                *_scope(ctx),
                terms.kind,
                terms.unit,
                terms.subject,
                terms.starts_at,
                terms.ends_at,
            ),
        ).fetchone()
        if not row:
            raise BudgetError("budget_conflict")
        ref, revision, kind = row[0], 1, terms.kind
    else:
        row = tx.execute(
            """SELECT work_kind FROM runtime.budget
               WHERE id=%s AND organization=%s AND domain_key=%s AND purpose=%s
               FOR UPDATE""",
            (ref, *_scope(ctx)),
        ).fetchone()
        if not row:
            raise BudgetError("not_found")
        revision = tx.execute(
            "SELECT max(revision) FROM runtime.budget_limit WHERE budget_id=%s", (ref,)
        ).fetchone()[0]
        if revision != terms.expected_revision:
            raise BudgetError("budget_conflict")
        revision += 1
        kind = row[0]
    if (kind == "exploration") != (terms.max_concurrency is not None):
        raise BudgetError("concurrency_required_for_exploration")
    tx.execute(
        """INSERT INTO runtime.budget_limit
            (budget_id,revision,ceiling,max_concurrency,basis,decision_id)
           VALUES (%s,%s,%s,%s,%s,%s)""",
        (ref, revision, terms.ceiling, terms.max_concurrency, terms.basis, decision),
    )
    return budget_details(tx, ctx, ref)


def _valid_amount(value):
    # PostgreSQL numeric 的整数和小数位上限。按指数判断，避免先展开科学计数法。
    return (
        isinstance(value, Decimal)
        and value.is_finite()
        and value >= 0
        and value.adjusted() < 131072
        and value.as_tuple().exponent >= -16383
    )


def _valid(amounts):
    return bool(amounts) and all(
        unit and _valid_amount(amount) for unit, amount in amounts.items()
    )


def _check_load(tx, threshold):
    # 只看本库其他客户端。监测关闭或无权读取其状态时，暂停额外探索。
    monitored, active, unknown = tx.execute(
        """SELECT current_setting('track_activities')='on',count(*) FILTER (WHERE state='active'),
               count(*) FILTER (WHERE state IS NULL OR state='disabled')
           FROM pg_stat_activity
           WHERE datname=current_database() AND backend_type='client backend'
             AND pid<>pg_backend_pid()"""
    ).fetchone()
    if not monitored or unknown or active >= threshold:
        raise BudgetError("load_high")


def reserve(
    tx: Session,
    ctx: RequestContext,
    work_ref: UUID,
    upper_bound: dict[str, Decimal],
    *,
    purpose_kind="exploration",
) -> None:
    """由已核执行资格的用例提供本次工作标识和可保证的成本上界。"""
    if not _valid(upper_bound):
        raise BudgetError("invalid_usage")
    budget_ids = [
        row[0]
        for row in tx.execute(
            """SELECT id FROM runtime.budget
               WHERE organization=%s AND domain_key=%s AND purpose=%s
                 AND work_kind=%s AND unit=ANY(%s::text[])
                 AND (subject IS NULL OR subject=%s)
                 AND starts_at<=statement_timestamp() AND statement_timestamp()<ends_at
               ORDER BY id FOR UPDATE""",
            (*_scope(ctx), purpose_kind, list(upper_bound), ctx.identity.subject),
        )
    ]
    # 等待其他预留或调额提交之后再读余额，避免沿用锁等待前的快照。
    rows = tx.execute(
        """SELECT id,revision,unit,available,max_concurrency FROM runtime.balance
           WHERE id=ANY(%s::uuid[]) AND ends_at>statement_timestamp()""",
        (budget_ids,),
    ).fetchall()
    if {row[2] for row in rows} != upper_bound.keys():
        raise BudgetError("budget_missing")
    if any(upper_bound[unit] > free for _, _, unit, free, _ in rows):
        raise BudgetError("budget_exhausted")
    if purpose_kind == "exploration":
        _check_load(tx, min(row[4] for row in rows))
    if not tx.execute(
        """INSERT INTO runtime.meter
              (work_id,identity_context,domain_key,purpose,scope,work_kind,request_ref)
           VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING work_id""",
        (
            work_ref,
            *_owner(ctx),
            purpose_kind,
            ctx.request_ref,
        ),
    ).fetchone():
        raise BudgetError("work_conflict")
    tx.execute(
        """INSERT INTO runtime.usage (work_id,unit,reserved)
           SELECT %s,unit,amount FROM unnest(%s::text[],%s::numeric[]) AS t(unit,amount)""",
        (work_ref, list(upper_bound), list(upper_bound.values())),
    )
    tx.execute(
        """INSERT INTO runtime.charge (budget_id,revision,work_id,unit)
           SELECT id,rev,%s,unit FROM unnest(%s::uuid[],%s::bigint[],%s::text[]) AS t(id,rev,unit)""",
        (work_ref, [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows]),
    )


def settle(
    tx: Session,
    ctx: RequestContext,
    work_ref: UUID,
    actual: dict[str, Decimal],
    evidence: str,
    *,
    decision=None,
) -> None:
    """仅结算有依据的单位。传零明确释放，对已结算项只允许相同凭据的重交。"""
    if not _valid(actual) or not evidence:
        raise BudgetError("invalid_usage")
    rows = tx.execute(
        """SELECT u.unit,u.actual,u.evidence FROM runtime.usage u
           JOIN runtime.meter m USING (work_id)
           WHERE work_id=%s AND m.identity_context=%s AND m.domain_key=%s AND m.purpose=%s
             AND m.scope=%s::text[] AND unit=ANY(%s::text[]) ORDER BY unit FOR UPDATE OF u""",
        (work_ref, *_owner(ctx), list(actual)),
    ).fetchall()
    if len(rows) != len(actual) or any(
        used is not None and (used != actual[unit] or original != evidence)
        for unit, used, original in rows
    ):
        raise BudgetError("usage_conflict")
    tx.execute(
        """UPDATE runtime.usage u SET actual=t.amount,evidence=%s,decision_id=%s,settled_at=clock_timestamp()
           FROM unnest(%s::text[],%s::numeric[]) AS t(unit,amount)
           WHERE u.work_id=%s AND u.unit=t.unit AND u.actual IS NULL""",
        (evidence, decision, list(actual), list(actual.values()), work_ref),
    )


def confirm_usage(tx, ctx, work_ref, actual, basis, decision):
    """执行方持有本次预留的排他锁。未结束的任务尝试由运行本身确认或取消。"""
    try:
        row = tx.execute(
            """SELECT a.id IS NOT NULL AND a.finished_at IS NULL
               FROM runtime.meter m LEFT JOIN runtime.attempt a ON a.id=m.work_id
               WHERE m.work_id=%s AND m.identity_context=%s AND m.domain_key=%s
                 AND m.purpose=%s AND m.scope=%s::text[] FOR UPDATE OF m NOWAIT""",
            (work_ref, *_owner(ctx)),
        ).fetchone()
    except LockNotAvailable:
        raise BudgetError("work_in_progress") from None
    if not row:
        raise BudgetError("not_found")
    if row[0]:
        raise BudgetError("work_in_progress")
    settle(tx, ctx, work_ref, actual, basis, decision=decision)


def usage(tx, ctx, *, work_ref=None, request_ref=None):
    rows = tx.execute(
        """SELECT m.work_id,m.request_ref,m.work_kind,m.reserved_at,
                  u.unit,u.reserved,u.actual,u.settled_at,u.evidence
           FROM runtime.meter m JOIN runtime.usage u USING(work_id)
           WHERE (m.work_id=%s OR m.request_ref=%s) AND m.identity_context=%s
             AND m.domain_key=%s AND m.purpose=%s AND m.scope=%s::text[]
           ORDER BY m.reserved_at,m.work_id,u.unit""",
        (work_ref, request_ref, *_owner(ctx)),
    )
    items = {}
    for work, request, kind, at, unit, held, used, settled, basis in rows:
        if work not in items:
            items[work] = {
                "workRef": work,
                "requestRef": request,
                "kind": kind,
                "reservedAt": at,
                "units": [],
            }
        items[work]["units"].append(
            {
                "unit": unit,
                "reserved": held,
                "actual": used,
                "settledAt": settled,
                "basis": basis,
            }
        )
    if not items:
        raise BudgetError("not_found")
    return items[work_ref] if work_ref else {"items": list(items.values())}
