"""计算定义与修订。调用实参不写回定义，固定引用独立于实读。"""

from dataclasses import dataclass
from uuid import UUID

from psycopg.types.json import Jsonb

from ..model.registry import DefinitionError, Domain, ensure_domain
from .logic import Computation
from .refs import LogicError
from .relation_types import Join


@dataclass(frozen=True)
class Revision:
    definition: UUID
    revision: UUID
    number: int
    previous: UUID | None
    stopped: bool
    body: Computation


def read(tx, domain: Domain, ref: UUID) -> Revision:
    row = tx.execute(
        """SELECT r.definition_id,r.ref,r.number,r.previous_id,r.stopped_by IS NOT NULL,r.body
           FROM computation.revision r JOIN computation.definition c ON c.ref=r.definition_id
           JOIN model.domain d ON d.id=c.domain_id
           WHERE d.organization=%s AND d.domain_key=%s AND r.ref=%s""",
        (domain.organization, domain.key, ref),
    ).fetchone()
    if not row:
        raise DefinitionError("not_found", "revision")
    return Revision(*row[:-1], Computation.model_validate(row[-1]))


def dependencies(body: Computation):
    for i, req in enumerate(body.requirements):
        if req.revision:
            yield {
                "location": ["requirements", str(i)],
                "model_revision": str(req.revision),
            }
    for i, node in enumerate(body.nodes):
        if isinstance(node, Join) and node.mapping:
            yield {"location": ["nodes", str(i)], "mapping_revision": str(node.mapping)}
    for i, upstream in enumerate(body.includes):
        yield {
            "location": ["includes", str(i)],
            "upstream_id": str(upstream.revision),
            "upstream_port": upstream.output,
        }


def register(
    tx,
    domain: Domain,
    body: Computation,
    decision: str,
    *,
    namespace=None,
    short_key=None,
    definition=None,
    previous=None,
) -> Revision:
    if definition is None:
        ensure_domain(tx, domain, decision)
        row = tx.execute(
            """INSERT INTO computation.definition(domain_id,namespace,short_key)
               SELECT id,%s,%s FROM model.domain WHERE organization=%s AND domain_key=%s
               ON CONFLICT DO NOTHING RETURNING ref""",
            (namespace, short_key, domain.organization, domain.key),
        ).fetchone()
        if not row:
            raise DefinitionError("identity_conflict", "shortKey")
        definition = row[0]
        number = 1
    else:
        head = tx.execute(
            """SELECT r.ref,r.number,r.body FROM computation.revision r
               JOIN computation.definition c ON c.ref=r.definition_id JOIN model.domain d ON d.id=c.domain_id
               WHERE c.ref=%s AND d.organization=%s AND d.domain_key=%s ORDER BY r.number DESC LIMIT 1""",
            (definition, domain.organization, domain.key),
        ).fetchone()
        if not head or head[0] != previous:
            raise DefinitionError("revision_conflict", "expectedRevision")
        if Computation.model_validate(head[2]) == body:
            raise DefinitionError("unchanged_version", "definition")
        number = head[1] + 1
    row = tx.execute(
        """WITH issued AS (
            INSERT INTO computation.revision(definition_id,previous_id,number,body,decision_id)
            VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING ref
        ), dependencies AS (
            INSERT INTO computation.dependency(revision_id,at_path,model_revision,mapping_revision,upstream_id,upstream_port)
            SELECT ref,location,model_revision,mapping_revision,upstream_id,upstream_port FROM issued
            CROSS JOIN jsonb_to_recordset(%s) AS deps(
                location text[],model_revision uuid,mapping_revision uuid,upstream_id uuid,upstream_port text)
        ) SELECT ref FROM issued""",
        (
            definition,
            previous,
            number,
            Jsonb(body.model_dump(mode="json")),
            decision,
            Jsonb(list(dependencies(body))),
        ),
    ).fetchone()
    if not row:
        raise DefinitionError("revision_conflict", "expectedRevision")
    return Revision(definition, row[0], number, previous, False, body)


def stop(tx, ref, decision):
    row = tx.execute(
        """UPDATE computation.revision SET stopped_by=%s
       WHERE ref=%s AND stopped_by IS NULL RETURNING ref""",
        (decision, ref),
    ).fetchone()
    if not row:
        raise DefinitionError("calculation_stopped", "revision")


def check_active(tx, revisions):
    refs = set(revisions)
    if refs:
        rows = tx.execute(
            """SELECT ref FROM computation.revision WHERE ref=ANY(%s::uuid[])
            AND stopped_by IS NULL ORDER BY ref FOR SHARE""",
            (list(refs),),
        ).fetchall()
        if len(rows) != len(refs):
            raise LogicError("calculation_stopped", ("revision",))
