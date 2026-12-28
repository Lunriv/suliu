"""保存观察引用与范围。每次复核追加判断，正式签发另记版本。"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg.types.json import Jsonb

from ..computation.plan import CalculationError
from .methods import METHOD_VERSION, Method


def _scope(ctx):
    return ctx.identity.organization, ctx.domain, ctx.purpose


@dataclass(frozen=True)
class Claim:
    id: UUID
    question: UUID
    definition: dict
    method: Method
    confirmation: dict | None


def _read_claim(row) -> Claim:
    if not row:
        raise CalculationError("not_found")
    ref, question, definition, criterion, confirmation = row
    return Claim(
        ref,
        question,
        definition,
        Method.model_validate(definition["method"] | {"criterion": criterion}),
        confirmation,
    )


def claim(tx, ctx, ref: UUID, *, change=False):
    row = tx.execute(
        """SELECT c.id,q.id,q.definition,c.criterion,c.confirmation
           FROM analytics.claim c JOIN analytics.question q ON c.question_id=q.id
           WHERE c.id=%s AND q.organization=%s AND q.domain_key=%s AND q.purpose=%s"""
        + (" FOR UPDATE OF c" if change else ""),
        (ref, *_scope(ctx)),
    ).fetchone()
    return _read_claim(row)


def resolve(
    tx,
    ctx,
    revision,
    definition,
    question_key,
    criterion,
    claim_key,
    confirmation,
    *,
    result_id=None,
):
    scope = _scope(ctx)
    row = tx.execute(
        """INSERT INTO analytics.question
           (organization,domain_key,purpose,model_revision,result_id,signature,definition)
           VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
        (*scope, revision, result_id, question_key, Jsonb(definition)),
    ).fetchone()
    if not row:
        row = tx.execute(
            """SELECT id FROM analytics.question
               WHERE organization=%s AND domain_key=%s AND purpose=%s AND signature=%s""",
            (*scope, question_key),
        ).fetchone()
    question = row[0]
    tx.execute(
        """INSERT INTO analytics.claim(question_id,signature,criterion,confirmation)
           VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (
            question,
            claim_key,
            Jsonb(criterion),
            Jsonb(confirmation) if confirmation else None,
        ),
    )
    ref = tx.execute(
        """SELECT id FROM analytics.claim WHERE question_id=%s AND signature=%s""",
        (question, claim_key),
    ).fetchone()[0]
    return claim(tx, ctx, ref, change=True)


@dataclass(frozen=True)
class Assessment:
    id: UUID
    claim: UUID
    previous: UUID | None
    measured: dict
    verdict: str
    independence: str
    method_version: str
    assessed_at: datetime


def assessment(tx, claim_id, ref=None, *, first=False) -> Assessment | None:
    args = (claim_id,)
    if first:
        condition = "a.previous IS NULL"
    elif ref is not None:
        condition = "a.id=%s"
        args += (ref,)
    else:
        condition = """NOT EXISTS (SELECT FROM analytics.assessment n
                       WHERE n.claim_id=a.claim_id AND n.previous=a.id)"""
    row = tx.execute(
        """SELECT a.id,a.claim_id,a.previous,a.measured,a.verdict,a.independence,
                  a.method_version,a.assessed_at
           FROM analytics.assessment a WHERE a.claim_id=%s AND """
        + condition,
        args,
    ).fetchone()
    if not row and ref:
        raise CalculationError("judgment_inapplicable")
    return Assessment(*row) if row else None


def challenged(tx, claim_id):
    return tx.execute(
        """SELECT EXISTS(SELECT FROM analytics.assessment
           WHERE claim_id=%s AND verdict='refuted')""",
        (claim_id,),
    ).fetchone()[0]


def note_exposure(tx, source, model, read, units, anonymous) -> bool:
    """已获准且实际读到的单位参与去重。唯一键同时裁决并发确认。"""
    tokens = units or anonymous
    if not tokens:
        return False
    inserted = tx.execute(
        """INSERT INTO analytics.exposure (source_id,model_revision,token,first_read)
           SELECT %s,%s,t,%s FROM unnest(%s::text[]) t ORDER BY t
           ON CONFLICT DO NOTHING""",
        (source, model, read, list(tokens)),
    ).rowcount
    if not units or inserted != len(units):
        return False
    return not anonymous or (
        tx.execute(
            """SELECT 1 FROM analytics.exposure
           WHERE source_id=%s AND model_revision=%s AND token=ANY(%s::text[]) LIMIT 1""",
            (source, model, list(anonymous)),
        ).fetchone()
        is None
    )


@dataclass(frozen=True)
class Evidence:
    role: str
    read_decision: UUID
    input_spec: dict
    scope_digest: str
    observed_digest: str


def evidence(tx, assessment_id) -> list[Evidence]:
    return [
        Evidence(*row)
        for row in tx.execute(
            """SELECT role,read_decision,input_spec,scope_digest,observed_digest
               FROM analytics.evidence WHERE assessment_id=%s ORDER BY item""",
            (assessment_id,),
        )
    ]


def assess(tx, claim_id, previous, decision, measured, verdict, independence, facts):
    ref = tx.execute(
        """INSERT INTO analytics.assessment
           (claim_id,previous,decision_id,method_version,measured,verdict,independence)
           VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (
            claim_id,
            previous,
            decision,
            METHOD_VERSION,
            Jsonb(measured),
            verdict,
            independence,
        ),
    ).fetchone()[0]
    for i, (fact, origins) in enumerate(facts):
        tx.execute(
            """INSERT INTO analytics.evidence
               (assessment_id,item,role,read_decision,input_spec,scope_digest,observed_digest)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                ref,
                i,
                fact.role,
                fact.read_decision,
                Jsonb(fact.input_spec),
                fact.scope_digest,
                fact.observed_digest,
            ),
        )
        if origins:
            tx.execute(
                """INSERT INTO analytics.evidence_origin
                   SELECT %s,%s,* FROM jsonb_to_recordset(%s)
                   AS src(contributor integer,submission_id uuid,content_id uuid,positions bigint[],paths jsonb)""",
                (ref, i, Jsonb(origins)),
            )
    return ref


@dataclass(frozen=True)
class Revision:
    finding_id: UUID
    revision: int
    decision: str
    issued_at: datetime
    valid_until: datetime | None
    expired: bool
    members: dict[UUID, tuple[UUID, bool]]


def find(tx, ctx, ref, *, change=False):
    row = tx.execute(
        """SELECT core_key FROM analytics.finding
           WHERE id=%s AND organization=%s AND domain_key=%s AND purpose=%s"""
        + (" FOR UPDATE" if change else ""),
        (ref, *_scope(ctx)),
    ).fetchone()
    if not row:
        raise CalculationError("not_found")
    return row[0]


def guard_delivery(tx, ctx, ref, version):
    """从重查版本、反证到本次释放正文，按签发的顺序与修订、复核互斥。"""
    rows = tx.execute(
        """SELECT f.id FROM analytics.finding f
           JOIN analytics.finding_claim i ON i.finding_id=f.id
           JOIN analytics.claim c ON c.id=i.claim_id
           WHERE f.id=%s AND i.revision=%s AND f.organization=%s
             AND f.domain_key=%s AND f.purpose=%s
           ORDER BY c.id FOR SHARE OF f,c""",
        (ref, version, *_scope(ctx)),
    ).fetchall()
    return bool(rows)


def revision(tx, ref, version=None):
    record = tx.execute(
        """SELECT revision,decision,issued_at,valid_until,
                  coalesce(valid_until<=statement_timestamp(),false)
           FROM analytics.finding_revision
           WHERE finding_id=%s AND (%s::bigint IS NULL OR revision=%s)
           ORDER BY revision DESC LIMIT 1""",
        (ref, version, version),
    ).fetchone()
    if not record:
        raise CalculationError("not_found")
    members = {
        claim: (judgment, required)
        for claim, judgment, required in tx.execute(
            """SELECT claim_id,assessment_id,required FROM analytics.finding_claim
               WHERE finding_id=%s AND revision=%s ORDER BY claim_id""",
            (ref, record[0]),
        )
    }
    return Revision(ref, *record, members)


def versions(tx, ref, requested):
    current = revision(tx, ref)
    selected = (
        current if current.revision == requested else revision(tx, ref, requested)
    )
    return selected, current


def create(tx, ctx, core_key):
    row = tx.execute(
        """INSERT INTO analytics.finding(organization,domain_key,purpose,core_key)
           VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
        (*_scope(ctx), core_key),
    ).fetchone()
    if not row:
        raise CalculationError("version_conflict")
    return row[0]


def revise(tx, ref, previous, decision, authority, basis, until, members):
    version = (previous or 0) + 1
    row = tx.execute(
        """WITH moment AS (SELECT clock_timestamp() AS now)
           INSERT INTO analytics.finding_revision
           (finding_id,revision,previous,decision,decision_id,basis,valid_until,issued_at)
           SELECT %s,%s,%s,%s,%s,%s,%s,now FROM moment
           WHERE %s::timestamptz IS NULL OR %s>now RETURNING issued_at""",
        (ref, version, previous, decision, authority, basis, until, until, until),
    ).fetchone()
    if not row:
        raise CalculationError("authority_expired")
    tx.execute(
        """INSERT INTO analytics.finding_claim
           SELECT %s,%s,* FROM unnest(%s::uuid[],%s::uuid[],%s::boolean[])""",
        (
            ref,
            version,
            list(members),
            [m[0] for m in members.values()],
            [m[1] for m in members.values()],
        ),
    )
    return {
        "findingRef": ref,
        "revision": version,
        "decision": decision,
        "issuedAt": row[0],
    }
