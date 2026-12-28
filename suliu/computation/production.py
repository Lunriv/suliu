"""生产事实。输入、输出和独立留存身份分开，实读依据不依赖当前采用头。"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg.types.json import Jsonb

from ..context import Identity
from ..model.descriptor import DataDescriptor
from .refs import LogicError
from .request import Evaluation


@dataclass(frozen=True)
class Saved:
    ref: UUID
    shape: str
    descriptor: DataDescriptor
    count: int
    expires: datetime
    state: str
    selection: UUID | None
    identity: Identity
    purpose: str
    authorization: UUID
    key: str
    binding: Evaluation
    evidence: dict
    carrier: UUID | None
    order: list[int] | None

    def owner(self, ctx):
        return self.identity == ctx.identity and self.purpose == ctx.purpose

    def available(self):
        if self.state != "available" or self.carrier is None:
            raise LogicError("result_unavailable", ("resultRef",))


def result(tx, domain, ref):
    row = tx.execute(
        """SELECT r.ref,r.shape,r.descriptor,r.member_count,r.expires_at,
           CASE WHEN r.closed_by IS NOT NULL THEN 'closed' WHEN r.expires_at<=statement_timestamp()
              THEN 'expired' ELSE 'available' END,r.selection_ref,a.identity_context,a.purpose,
           a.grant_id,p.output_key,p.binding,p.evidence,c.id,c.logical_positions
           FROM computation.result r JOIN model.domain d ON d.id=r.domain_id
           JOIN computation.production p ON p.result_id=r.ref JOIN governance.audit a ON a.id=p.decision_id
           LEFT JOIN storage.representation c ON c.result_id=r.ref AND c.active AND c.layout='jsonb-v1'
             AND c.valid_until>statement_timestamp()
           WHERE r.ref=%s AND d.organization=%s AND d.domain_key=%s""",
        (ref, domain.organization, domain.key),
    ).fetchone()
    if not row:
        raise LogicError("not_found", ("resultRef",))
    return Saved(
        *row[:2],
        DataDescriptor.model_validate(row[2]),
        *row[3:7],
        Identity(**row[7]),
        *row[8:11],
        Evaluation.model_validate(row[11]),
        *row[12:],
    )


def reserve(tx, domain, output, expires):
    row = tx.execute(
        """INSERT INTO computation.result (domain_id,shape,descriptor,member_count,expires_at)
           SELECT id,%s,%s,%s,%s FROM model.domain
           WHERE organization=%s AND domain_key=%s AND clock_timestamp()<%s RETURNING ref""",
        (
            output.shape,
            Jsonb(output.descriptor.model_dump(mode="json")),
            len(output.members),
            expires,
            domain.organization,
            domain.key,
            expires,
        ),
    ).fetchone()
    if not row:
        raise LogicError("invalid_expiry", ("expiresAt",))
    return row[0]


def record(
    tx,
    decision,
    request,
    key,
    evidence,
    segments,
    *,
    result=None,
    content=None,
    combinations=(),
):
    return tx.execute(
        """WITH p AS (
            INSERT INTO computation.production(calculation_id,decision_id,output_key,result_id,content_id,binding,evidence)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING ref
        ), sources AS (
            INSERT INTO computation.production_input(production_id,role_key,ordinal,submission_id,content_id,
                result_id,read_decision,input_scope,dependencies)
            SELECT p.ref,i.role_key,i.ordinal,i.submission_id,i.content_id,i.result_id,
                i.read_decision,i.input_scope,i.dependencies FROM p CROSS JOIN jsonb_to_recordset(%s) AS i(
                  role_key text,ordinal bigint,submission_id uuid,content_id uuid,result_id uuid,read_decision uuid,
                  input_scope jsonb,dependencies jsonb)
        ), links AS (
            INSERT INTO computation.production_combination(production_id,decision_id)
            SELECT p.ref,unnest(%s::uuid[]) FROM p
        ) SELECT ref FROM p""",
        (
            request.revision,
            decision,
            key,
            result,
            content,
            Jsonb(request.model_dump(mode="json")),
            Jsonb(evidence),
            Jsonb(segments),
            list(combinations),
        ),
    ).fetchone()[0]


def check_available(tx, refs):
    if refs and tx.execute(
        """SELECT count(*) FROM (SELECT ref FROM computation.result WHERE ref=ANY(%s::uuid[])
             AND closed_by IS NULL AND expires_at>clock_timestamp() ORDER BY ref FOR SHARE) current_refs""",
        (list(refs),),
    ).fetchone()[0] != len(set(refs)):
        raise LogicError("result_unavailable", ("resultRef",))
