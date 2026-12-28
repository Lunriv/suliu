"""按同一目标分区的两次选择观察变化。质量以当次采用为准，影响按当前维护状态查证。"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from psycopg.rows import dict_row

from .governance.policy import Target, Use
from .governance.quality import QualitySummary, quality_item
from .governance.records import (
    GrantError,
    authorized_transaction,
    require,
)
from .model.descriptor import Spec
from .operations_maintenance import impact


class AdoptionObservation(Spec):
    selection: UUID
    content: UUID
    model_revision: UUID
    adopted_at: datetime
    oldest_receipt: datetime | None
    newest_receipt: datetime | None
    coverage: Literal["complete", "partial", "unknown"]
    members: int | None
    requirement: UUID
    judgment: UUID | None
    quality: QualitySummary | None
    verdict: str | None


class ImpactedPort(Spec):
    task_ref: UUID
    run_ref: UUID
    port: str


class Affected(Spec):
    items: list[ImpactedPort]
    truncated: bool


class DatasetChanges(Spec):
    dataset: UUID
    scope_key: str | None
    as_of: datetime
    current: AdoptionObservation
    previous: AdoptionObservation | None
    member_delta: int | None
    model_changed: bool | None
    quality_comparable: bool
    impact: Affected | None = None
    refreshed: Affected | None = None


def _selections(tx, ctx, dataset, options):
    rows = tx.execute(
        """WITH chosen AS (
            SELECT a.* FROM storage.adoption a
            JOIN storage.dataset x ON x.id=a.dataset_id
            JOIN model.domain d ON d.id=x.domain_id
            WHERE a.dataset_id=%(dataset)s AND d.organization=%(organization)s AND d.domain_key=%(domain)s
              AND (%(selection)s::uuid IS NULL OR a.id=%(selection)s)
              AND (a.scope_key=coalesce(%(scope)s,'') OR
                   (%(selection)s::uuid IS NOT NULL AND %(scope)s::text IS NULL))
            ORDER BY a.number DESC LIMIT 1
        )
        SELECT statement_timestamp() AS cutoff,a.scope_key,a.id AS selection,
               a.effective_at AS adopted_at,a.requirement_id AS requirement,
               r.id AS content,r.model_revision,r.coverage,r.member_count AS members,
               receipts.*,j.id AS judgment,j.verdict,j.stage,g.purpose,
               j.observation-'gaps'-'exceptions' AS observation,q.rules->'quality' AS rules
        FROM chosen c JOIN storage.adoption a
          ON (c.dataset_id,c.scope_key)=(a.dataset_id,a.scope_key)
          AND (a.id=c.id OR
               (a.id=coalesce(%(previous)s::uuid,c.previous_id) AND a.number<c.number))
        JOIN storage.revision r ON r.id=a.revision_id
        JOIN storage.requirement q ON q.id=a.requirement_id
        LEFT JOIN governance.judgment j ON j.id=a.judgment_id
        LEFT JOIN governance.audit g ON g.id=j.decision_id
        CROSS JOIN LATERAL (
           SELECT min(s.received_at) AS oldest_receipt,max(s.received_at) AS newest_receipt
           FROM ingestion.submission s JOIN (
               SELECT submission_id FROM storage.source_part WHERE revision_id=r.id
               UNION SELECT submission_id FROM storage.membership_basis(r.id)
           ) source ON source.submission_id=s.id
        ) receipts
        ORDER BY a.number DESC""",
        {
            "dataset": dataset,
            "domain": ctx.domain,
            "organization": ctx.identity.organization,
            "scope": options.scopeKey,
            "selection": options.selection,
            "previous": options.previous,
        },
    )
    rows.row_factory = dict_row
    selected = rows.fetchall()
    if not selected or options.previous and len(selected) != 2:
        raise GrantError("not_found")
    return selected


def _observation(row):
    # 沿用血缘核查的受控汇总，不披露条件、逐行例外或未采用的判断。
    data = {
        key: row[key] for key in AdoptionObservation.model_fields if key != "quality"
    }
    data["quality"] = quality_item(row).get("quality") if row["judgment"] else None
    return AdoptionObservation(**data)


def _comparable(current, previous):
    if not previous or not current.quality or not previous.quality:
        return False
    a, b = current.quality, previous.quality
    return (
        current.model_revision == previous.model_revision
        and current.requirement == previous.requirement
        and current.coverage == previous.coverage == "complete"
        and a.purpose == b.purpose
        and a.observation.total == b.observation.total
        and bool(a.observation.total)
        and not (a.observation.gaps() or b.observation.gaps())
    )


def inspect_changes(db, ctx, dataset, options):
    with authorized_transaction(db, ctx) as tx:
        tx.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        require(tx, ctx, Use("trace", Target(kind="domain")))
        rows = _selections(tx, ctx, dataset, options)
        require(
            tx,
            ctx,
            Use("verify_quality", Target(kind="dataset", ref=dataset)),
            ancestors=tuple(
                v for r in rows for v in (r["content"], r["model_revision"])
            ),
        )
        cutoff, scope = rows[0]["cutoff"], rows[0]["scope_key"]
        current = _observation(rows[0])
        previous = _observation(rows[1]) if len(rows) == 2 else None
        delta = None
        impacts = {}
        if previous:
            if current.members is not None and previous.members is not None:
                delta = current.members - previous.members
            impacts = impact(tx, db, ctx, previous.selection, current.selection)
        return DatasetChanges(
            dataset=dataset,
            scope_key=scope or None,
            as_of=cutoff,
            current=current,
            previous=previous,
            member_delta=delta,
            model_changed=current.model_revision != previous.model_revision
            if previous
            else None,
            quality_comparable=_comparable(current, previous),
            **impacts,
        )
