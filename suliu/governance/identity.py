"""M06 只维护指定来源修订对的结论。按有效时间取交集，获知顺序由追加的决定确定。"""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from psycopg.rows import class_row
from pydantic import Field, model_validator

from ..model.changes import TimePoint
from ..model.descriptor import Name, Spec
from .records import GrantError


class IdentityChange(Spec):
    action: Literal["propose", "confirm", "release"]
    relation: Literal["same", "different"] | None = None
    basis: Name
    previous: UUID | None = Field(
        description="覆盖本次有效范围的原决定。首次声明传 null。"
    )
    valid_from: TimePoint
    valid_until: TimePoint | None = None

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        if self.valid_until and self.valid_until <= self.valid_from:
            raise ValueError("invalid identity period")
        if (self.action == "release") != (self.relation is None):
            raise ValueError("relation required except on release")
        return self


class IdentityDecision(Spec):
    decision: UUID
    previous: UUID | None
    previous_known_at: datetime | None
    known_at: datetime
    valid_from: datetime
    valid_until: datetime | None
    action: Literal["propose", "confirm", "release"]
    relation: Literal["same", "different"] | None
    basis: Name


class IdentityResult(Spec):
    """status 是指定点的适用结论，record 保留原始决定。pending 和 unknown 均不证明同一或不同。"""

    status: Literal["unknown", "pending", "same", "different", "released"]
    record: IdentityDecision | None
    reason: Literal["source_not_established"] | None = None


def _result(item, established):
    if not item:
        return IdentityResult(status="unknown", record=None)
    if item.action == "release":
        return IdentityResult(status="released", record=item)
    if not established:
        return IdentityResult(
            status="pending", record=item, reason="source_not_established"
        )
    return IdentityResult(
        status=item.relation if item.action == "confirm" else "pending", record=item
    )


_PAIR = "first_revision=%s AND second_revision=%s AND purpose=%s AND scope_key=%s"


def link_snapshot(tx, left, right, purpose, scope, valid_at, known_at):
    """一次取回两侧之间实际存在的直接关系。未查到的对保持未知，不构造笛卡尔积。"""
    if not left or not right:
        return {}
    rows = tx.execute(
        """SELECT DISTINCT ON(first_revision,second_revision)
               first_revision,second_revision,id,action,relation
           FROM governance.identity_link
           WHERE purpose=%s AND scope_key=%s AND valid @> %s::timestamptz
             AND known_at<=coalesce(%s,statement_timestamp())
             AND (first_revision=ANY(%s::bigint[]) AND second_revision=ANY(%s::bigint[])
                  OR first_revision=ANY(%s::bigint[]) AND second_revision=ANY(%s::bigint[]))
           ORDER BY first_revision,second_revision,number DESC""",
        (
            purpose,
            scope,
            valid_at,
            known_at,
            list(left),
            list(right),
            list(right),
            list(left),
        ),
    )
    return {
        (a, b): (str(ref), relation if action == "confirm" else action)
        for a, b, ref, action, relation in rows
    }


def resolve_identity(tx, pair, valid_at, known_at, established):
    """只查指定两端的直接判断，不沿第三方关系传递。"""
    cursor = tx.execute(
        """SELECT id AS decision,previous_id AS previous,(SELECT known_at FROM governance.identity_link WHERE id=l.previous_id) AS previous_known_at,
                  known_at,lower(valid) AS valid_from,upper(valid) AS valid_until,action,relation,basis
           FROM governance.identity_link l WHERE """
        + _PAIR
        + """
           AND valid @> %s::timestamptz AND known_at<=coalesce(%s,transaction_timestamp())
           ORDER BY number DESC LIMIT 1""",
        (*pair, valid_at, known_at),
    )
    cursor.row_factory = class_row(IdentityDecision)
    return _result(cursor.fetchone(), established)


def record_identity(tx, pair, command: IdentityChange, audits, established):
    """一次只修订一个仍适用的区间。局部解除保留原区间两侧，历史记录不回写。"""
    start, end = command.valid_from, command.valid_until
    number, prior, known, action, covers = tx.execute(
        """WITH history AS (SELECT * FROM governance.identity_link WHERE """
        + _PAIR
        + """)
           SELECT next_number,id,known_at,action,valid @> requested
           FROM (SELECT coalesce(max(number),0)+1 next_number,tstzrange(%s,%s,'[)') requested FROM history) n
           LEFT JOIN LATERAL (SELECT * FROM history WHERE valid && requested ORDER BY number DESC LIMIT 1) latest ON true""",
        (*pair, start, end),
    ).fetchone()
    if prior != command.previous or (prior and not covers):
        raise GrantError("identity_conflict")
    if command.action == "release":
        if not prior or action == "release":
            raise GrantError("identity_conflict")
    elif action == "confirm" or (action == "propose" and command.action == "propose"):
        raise GrantError("identity_conflict")
    if command.action == "confirm" and not established:
        raise GrantError("source_not_established")
    cursor = tx.execute(
        """INSERT INTO governance.identity_link
            (first_revision,second_revision,purpose,scope_key,number,previous_id,valid,action,relation,basis,first_audit,second_audit)
           VALUES (%s,%s,%s,%s,%s,%s,tstzrange(%s,%s,'[)'),%s,%s,%s,%s,%s)
           ON CONFLICT (first_revision,second_revision,purpose,scope_key,number) DO NOTHING
           RETURNING id AS decision,previous_id AS previous,%s::timestamptz AS previous_known_at,
                  known_at,lower(valid) AS valid_from,upper(valid) AS valid_until,action,relation,basis""",
        (
            *pair,
            number,
            prior,
            start,
            end,
            command.action,
            command.relation,
            command.basis,
            *audits,
            known,
        ),
    )
    cursor.row_factory = class_row(IdentityDecision)
    row = cursor.fetchone()
    if not row:
        raise GrantError("identity_conflict")
    return _result(row, established)
