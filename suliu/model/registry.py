"""在调用方提供的 PostgreSQL 会话中读写定义及其修订版本。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from ..database import Session
from .descriptor import (
    ChangePolicy,
    ContractBody,
    DataDescriptor,
    Draft,
    MappingBody,
    ModelBody,
    ServiceContract,
    Spec,
    leaf_paths,
)


class DefinitionError(Exception):
    def __init__(self, reason: str, location: str):
        super().__init__(reason)
        self.reason = reason
        self.location = location


@dataclass(frozen=True)
class Domain:
    organization: str
    key: str


@dataclass(frozen=True)
class Definition:
    namespace: str
    kind: str
    short_key: str


@dataclass(frozen=True)
class Receipt:
    definition: UUID
    revision: UUID
    number: int
    issued: bool


@dataclass(frozen=True)
class Revision:
    definition_id: UUID
    revision: UUID
    number: int
    previous: UUID | None
    issued: bool
    name: Definition
    draft: Draft


@dataclass(frozen=True)
class ResolvedModel:
    domain: Domain
    definition_id: UUID
    revision: UUID
    structure_version: str
    semantic_version: str
    descriptor: DataDescriptor
    contract_revision: UUID | None
    changes: ChangePolicy | None = None


def definition_exists(tx: Session, domain: Domain, ref: UUID) -> bool:
    return (
        tx.execute(
            """
        SELECT 1 FROM model.definition m JOIN model.domain d ON m.domain_id=d.id
        WHERE m.id=%s AND d.organization=%s AND d.domain_key=%s
        """,
            (ref, domain.organization, domain.key),
        ).fetchone()
        is not None
    )


def get_revision(
    tx: Session, domain: Domain, revision: UUID, *, change=False
) -> Revision:
    # 同一事务的多个输入、输出会反复解析签发版。草稿、锁定读取和退役决定仍查库。
    key = (domain, revision)
    if not change and key in tx.issued_revisions:
        return tx.issued_revisions[key]
    row = tx.execute(
        """
        SELECT d.id, r.id, r.number, r.previous_id, r.issued_at IS NOT NULL,
               d.namespace, d.kind, d.short_key, r.label, r.structure_version, r.semantic_version, r.body
        FROM model.revision r JOIN model.definition d ON d.id = r.definition_id
        JOIN model.domain g ON g.id = d.domain_id
        WHERE g.organization = %s AND g.domain_key = %s AND r.id = %s
        """
        + (" FOR NO KEY UPDATE OF r" if change else ""),
        (domain.organization, domain.key, revision),
    ).fetchone()
    if not row:
        raise DefinitionError("not_found", "revision")
    result = Revision(
        *row[:5],
        Definition(*row[5:8]),
        Draft(
            label=row[8],
            structure_version=row[9],
            semantic_version=row[10],
            body=row[11],
        ),
    )
    if result.issued:
        tx.issued_revisions[key] = result
    return result


type RetirementAction = Literal["stop_adoption", "retire"]
type UseScope = Literal["binding", "adoption", "all"]


class RetirementDecision(Spec):
    decision: UUID
    action: RetirementAction
    applies_to: UseScope
    decided_at: datetime
    effective_at: datetime
    effective: bool


def retirements(tx: Session, revision: UUID):
    return [
        RetirementDecision(
            decision=ref,
            action=action,
            applies_to=scope,
            decided_at=at,
            effective_at=start,
            effective=active,
        )
        for ref, action, scope, at, start, active in tx.execute(
            """SELECT id,action,applies_to,decided_at,effective_at,effective_at<=statement_timestamp()
           FROM model.retirement WHERE revision_id=%s ORDER BY decided_at""",
            (revision,),
        )
    ]


def admit_new_use(tx: Session, usage: Literal["binding", "adoption"], *revisions: UUID):
    """只在建立新依赖时调用。与停止决定在同一签发版上排序，等待后再读已提交的决定。"""
    refs = list(set(revisions))
    tx.execute(
        "SELECT id FROM model.revision WHERE id=ANY(%s::uuid[]) ORDER BY id FOR SHARE",
        (refs,),
    )
    check_new_use(tx, usage, refs)


def check_new_use(tx: Session, usage: Literal["binding", "adoption"], refs: list[UUID]):
    """检查当前停止决定。真正建立依赖仍须通过 admit_new_use 排序。"""
    stopped = tx.execute(
        """SELECT action FROM model.retirement WHERE revision_id=ANY(%s::uuid[])
           AND applies_to IN ('all',%s) AND effective_at<=statement_timestamp()
           ORDER BY action='retire' DESC LIMIT 1""",
        (refs, usage),
    ).fetchone()
    if stopped:
        raise DefinitionError(
            "revision_retired" if stopped[0] == "retire" else "adoption_stopped", usage
        )


def check_retirement(
    tx, target: Revision, action: RetirementAction, applies_to: UseScope
):
    if not target.issued:
        raise DefinitionError("unissued_revision", "revision")
    uses = (
        {"binding"}
        if isinstance(target.draft.body, (ContractBody, ServiceContract))
        else {"binding", "adoption"}
    )
    requested = uses if applies_to == "all" else {applies_to}
    if not requested <= uses or (action == "retire" and applies_to != "all"):
        raise DefinitionError("invalid_retirement_scope", "appliesTo")
    prior = retirements(tx, target.revision)
    stops = {
        use
        for p in prior
        if p.action == "stop_adoption"
        for use in (uses if p.applies_to == "all" else {p.applies_to})
    }
    if any(p.action == "retire" for p in prior) or (
        action == "stop_adoption" and stops & requested
    ):
        raise DefinitionError("retirement_conflict", "revision")
    if action == "retire" and (stops != uses or not all(p.effective for p in prior)):
        raise DefinitionError("stop_required", "revision")


def record_retirement(tx, revision, action, applies_to, effective_at, reason, evidence):
    row = tx.execute(
        """INSERT INTO model.retirement(revision_id,action,applies_to,effective_at,reason,evidence)
           SELECT %s,%s,%s,coalesce(%s,statement_timestamp()),%s,%s
           WHERE %s::timestamptz IS NULL OR %s>=statement_timestamp()
           RETURNING id,decided_at,effective_at,effective_at<=statement_timestamp()""",
        (
            revision,
            action,
            applies_to,
            effective_at,
            reason,
            Jsonb(evidence),
            effective_at,
            effective_at,
        ),
    ).fetchone()
    if not row:
        raise DefinitionError("backdated_retirement", "effectiveAt")
    return RetirementDecision(
        decision=row[0],
        action=action,
        applies_to=applies_to,
        decided_at=row[1],
        effective_at=row[2],
        effective=row[3],
    )


def is_historical(tx: Session, revision: Revision) -> bool:
    return (
        revision.issued
        and tx.execute(
            "SELECT EXISTS(SELECT 1 FROM model.revision WHERE previous_id=%s AND issued_at IS NOT NULL)",
            (revision.revision,),
        ).fetchone()[0]
    )


def referenced_model(source: Revision) -> Revision:
    if not isinstance(source.draft.body, ModelBody):
        raise DefinitionError("model_required", "modelRevision")
    if not source.issued:
        raise DefinitionError("unissued_dependency", "modelRevision")
    return source


def catalog_models(tx, domain, refs):
    """目录只使用已签发模型。每个修订批量读取一次，不展开契约或样本。"""
    if not refs:
        return {}
    rows = tx.execute(
        """SELECT r.id,r.definition_id,r.label,r.body->'descriptor'
           FROM model.revision r JOIN model.definition m ON m.id=r.definition_id
           JOIN model.domain d ON m.domain_id=d.id
           WHERE r.id=ANY(%s::uuid[]) AND m.kind='model' AND r.issued_at IS NOT NULL
             AND d.organization=%s AND d.domain_key=%s""",
        (list(refs), domain.organization, domain.key),
    )
    return {
        ref: (definition, label, DataDescriptor.model_validate(body))
        for ref, definition, label, body in rows
    }


def catalog_mappings(tx, domain, refs, purpose):
    """只给出已签发、当前适用的声明，授权和组合准入另行判断。"""
    if not refs:
        return
    rows = tx.execute(
        """SELECT r.id,r.body,statement_timestamp()
           FROM model.revision r JOIN model.definition m ON m.id=r.definition_id
           JOIN model.domain d ON d.id=m.domain_id
           WHERE m.kind='mapping' AND d.organization=%s AND d.domain_key=%s
             AND r.issued_at IS NOT NULL AND EXISTS (
                SELECT FROM model.binding b WHERE b.revision_id=r.id
                AND b.target_revision=ANY(%s::uuid[]))
             AND NOT EXISTS (SELECT FROM model.retirement t WHERE t.revision_id=r.id
                AND t.effective_at<=statement_timestamp() AND t.action='retire')
           ORDER BY r.id""",
        (domain.organization, domain.key, list(refs)),
    )
    for ref, raw, now in rows:
        body = MappingBody.model_validate(raw)
        if (
            purpose in body.purposes
            and body.valid_from <= now
            and (body.valid_until is None or now < body.valid_until)
        ):
            yield ref, body


def resolve_model(
    tx: Session,
    domain: Domain,
    *,
    revision: UUID | None = None,
    definition_id: UUID | None = None,
    number: int | None = None,
) -> ResolvedModel:
    """只解析已签版本。指定父对象或版号时一并核对，不隐式选择最新版。"""
    if revision is None:
        if definition_id is None:
            raise DefinitionError("missing_reference", "definition")
        rows = tx.execute(
            """
            SELECT r.id FROM model.revision r
            JOIN model.definition d ON d.id = r.definition_id
            JOIN model.domain g ON g.id = d.domain_id
            WHERE g.organization = %s AND g.domain_key = %s AND d.id = %s
              AND r.issued_at IS NOT NULL AND (%s::bigint IS NULL OR r.number = %s)
            LIMIT 2
            """,
            (domain.organization, domain.key, definition_id, number, number),
        ).fetchall()
        if not rows:
            raise DefinitionError("not_found", "revision")
        if len(rows) != 1:
            raise DefinitionError("ambiguous_revision", "revision")
        revision = rows[0][0]

    target = get_revision(tx, domain, revision)
    if (definition_id is not None and target.definition_id != definition_id) or (
        number is not None and number != target.number
    ):
        raise DefinitionError("reference_conflict", "revision")
    if not target.issued:
        raise DefinitionError("unissued_revision", "revision")
    return interpret_revision(tx, domain, target)


def interpret_revision(tx: Session, domain: Domain, target: Revision) -> ResolvedModel:
    body = target.draft.body
    if isinstance(body, ContractBody):
        return model_view(
            domain, get_revision(tx, domain, body.model_revision), contract=target
        )
    return model_view(domain, target)


def model_view(
    domain: Domain, model: Revision, *, contract: Revision | None = None
) -> ResolvedModel:
    """比较允许模型草稿。经契约解释时须引用已签模型，保留该契约自己的变化声明。"""
    draft = model.draft
    if contract:
        referenced_model(model)
    elif not isinstance(draft.body, ModelBody):
        raise DefinitionError("model_required", "revision")
    return ResolvedModel(
        domain,
        model.definition_id,
        model.revision,
        draft.structure_version,
        draft.semantic_version,
        draft.body.descriptor,
        contract.revision if contract else None,
        contract.draft.body.changes if contract else None,
    )


def resolve_inputs(tx: Session, target: ResolvedModel, contracts: set[UUID]):
    """按实际绑定一次解析所有已签来源。同一模型的不同契约仍分别保留变化声明。"""
    domain = target.domain
    rows = tx.execute(
        """SELECT c.id,c.body->'changes',m.id,m.definition_id,m.structure_version,m.semantic_version,
                  CASE WHEN m.id<>%s THEN m.body->'descriptor' END
           FROM model.binding b JOIN model.revision c ON c.id=b.revision_id
           JOIN model.revision m ON m.id=b.target_revision
           JOIN model.definition d ON d.id=c.definition_id
           JOIN model.definition t ON t.id=m.definition_id AND t.domain_id=d.domain_id
           JOIN model.domain g ON g.id=d.domain_id
           WHERE g.organization=%s AND g.domain_key=%s AND b.revision_id=ANY(%s::uuid[])
             AND b.direction='input' AND b.role='model' AND b.ordinal=0
             AND c.issued_at IS NOT NULL AND m.issued_at IS NOT NULL""",
        (target.revision, domain.organization, domain.key, list(contracts)),
    )
    descriptors = {target.revision: target.descriptor}
    result = {}
    for contract, changes, revision, definition, structure, semantic, raw in rows:
        if revision not in descriptors:
            descriptors[revision] = DataDescriptor.model_validate(raw)
        result[contract] = ResolvedModel(
            domain,
            definition,
            revision,
            structure,
            semantic,
            descriptors[revision],
            contract,
            ChangePolicy.model_validate(changes) if changes else None,
        )
    if result.keys() != contracts:
        raise DefinitionError("not_found", "revision")
    return result


def mapping_endpoints(tx: Session, domain: Domain, body: MappingBody):
    """组织来自已核上下文。域、修订、粒度和局部路径必须共同成立。"""
    models = []
    for side in ("source", "target"):
        end = getattr(body, side)
        model = resolve_model(
            tx, Domain(domain.organization, end.domain), revision=end.revision
        )
        if model.descriptor.grain != end.grain:
            raise DefinitionError("invalid_definition", side + ".grain")
        for i, link in enumerate(body.fields):
            try:
                model.descriptor.field(getattr(link, side))
            except KeyError:
                raise DefinitionError(
                    "invalid_definition", f"fields.{i}.{side}"
                ) from None
        models.append(model)
    return models


def ensure_domain(tx: Session, domain: Domain, basis: str):
    if not basis:
        raise DefinitionError("missing_authority", "domain")
    tx.execute(
        """INSERT INTO model.domain (organization,domain_key,registration_basis)
        VALUES (%s,%s,%s) ON CONFLICT (organization,domain_key) DO NOTHING""",
        (domain.organization, domain.key, basis),
    )


def register_model(
    tx: Session,
    domain: Domain,
    target: Definition | UUID,
    draft: Draft,
    previous: UUID | None,
    basis: str,
) -> Receipt:
    if not basis:
        raise DefinitionError("missing_authority", "domain")
    if isinstance(draft.body, ContractBody):
        model = get_revision(tx, domain, draft.body.model_revision)
        if not isinstance(model.draft.body, ModelBody):
            raise DefinitionError("model_required", "modelRevision")
        if draft.body.changes:
            try:
                draft.body.changes.bind(model.draft.body.descriptor)
            except KeyError:
                raise DefinitionError(
                    "invalid_definition", "changes.writable"
                ) from None
    if isinstance(draft.body, ServiceContract):
        models = {
            ref: resolve_model(tx, domain, revision=ref) for ref in draft.body.models
        }
        for port in draft.body.ports:
            model = models[port.model_revision]
            if model.contract_revision:
                raise DefinitionError("model_required", "ports.modelRevision")
            paths = {
                leaf
                for key, node in model.descriptor.fields.items()
                for leaf in leaf_paths(node.value, (key,))
            }
            if len(set(port.fields)) != len(port.fields) or not paths.issuperset(
                port.fields
            ):
                raise DefinitionError("invalid_definition", "ports.fields")
    if isinstance(draft.body, MappingBody):
        mapping_endpoints(tx, domain, draft.body)
    if isinstance(target, Definition):
        if target.kind != draft.body.kind:
            raise DefinitionError("kind_conflict", "kind")
        if previous is not None:
            raise DefinitionError("revision_conflict", "expectedRevision")
        ensure_domain(tx, domain, basis)
        row = tx.execute(
            """
            INSERT INTO model.definition (domain_id,namespace,kind,short_key)
            SELECT id,%s,%s,%s FROM model.domain WHERE organization=%s AND domain_key=%s
            ON CONFLICT (domain_id,namespace,kind,short_key) DO NOTHING RETURNING id
            """,
            (
                target.namespace,
                target.kind,
                target.short_key,
                domain.organization,
                domain.key,
            ),
        ).fetchone()
        if not row:
            raise DefinitionError("identity_conflict", "shortKey")
        definition_id = row[0]
    else:
        definition_id = target
        state = tx.execute(
            """
            SELECT d.kind,
                (SELECT id FROM model.revision WHERE definition_id=d.id
                 AND issued_at IS NOT NULL ORDER BY number DESC LIMIT 1)
            FROM model.definition d JOIN model.domain g ON g.id=d.domain_id
            WHERE d.id=%s AND g.organization=%s AND g.domain_key=%s
            """,
            (definition_id, domain.organization, domain.key),
        ).fetchone()
        if not state:
            raise DefinitionError("not_found", "definition")
        if state[0] != draft.body.kind:
            raise DefinitionError("kind_conflict", "kind")
        if previous != state[1]:
            raise DefinitionError("revision_conflict", "expectedRevision")

    row = tx.execute(
        """
        INSERT INTO model.revision
            (definition_id,number,previous_id,label,structure_version,semantic_version,body)
        SELECT %s,coalesce(max(number),0)+1,%s,%s,%s,%s,%s
        FROM model.revision WHERE definition_id=%s
        ON CONFLICT (definition_id,number) DO NOTHING RETURNING id,number
        """,
        (
            definition_id,
            previous,
            draft.label,
            draft.structure_version,
            draft.semantic_version,
            Jsonb(
                draft.body.model_dump(
                    mode="json",
                    exclude={"changes"}
                    if isinstance(draft.body, ContractBody) and not draft.body.changes
                    else set(),
                )
            ),
            definition_id,
        ),
    ).fetchone()
    if not row:
        raise DefinitionError("revision_conflict", "expectedRevision")
    return Receipt(definition_id, row[0], row[1], False)


def issue_revision(
    tx: Session, domain: Domain, target: Revision, expected: UUID | None, evidence: dict
) -> None:
    if not evidence.get("basis"):
        raise DefinitionError("missing_authority", "issuance")
    if target.issued or target.previous != expected:
        raise DefinitionError("revision_conflict", "expectedRevision")
    body = target.draft.body
    source = (
        referenced_model(get_revision(tx, domain, body.model_revision))
        if isinstance(body, ContractBody)
        else None
    )
    if source:
        admit_new_use(tx, "binding", source.revision)
    elif isinstance(body, ServiceContract):
        admit_new_use(tx, "binding", *body.models)
    elif isinstance(body, MappingBody):
        endpoints = mapping_endpoints(tx, domain, body)
        admit_new_use(
            tx,
            "binding",
            body.source.revision,
            body.target.revision,
            *(e.revision for e in endpoints),
        )
    try:
        updated = tx.execute(
            """
            UPDATE model.revision SET issued_at=clock_timestamp(),issuance=%s
            WHERE id=%s AND issued_at IS NULL RETURNING id
            """,
            (Jsonb(evidence), target.revision),
        ).fetchone()
    except UniqueViolation as exc:
        if exc.diag.constraint_name != "one_successor":
            raise
        raise DefinitionError("revision_conflict", "expectedRevision") from exc
    if not updated:
        raise DefinitionError("revision_conflict", "expectedRevision")
    if source:
        tx.execute(
            """
            INSERT INTO model.binding (revision_id,role,ordinal,target_revision,direction)
            VALUES (%s,'model',0,%s,'input')
            """,
            (target.revision, source.revision),
        )
    elif isinstance(body, MappingBody):
        tx.execute(
            """INSERT INTO model.binding (revision_id,role,ordinal,target_revision,direction)
               VALUES (%s,%s,0,%s,%s),(%s,%s,1,%s,%s)""",
            (
                target.revision,
                body.source.role,
                body.source.revision,
                body.direction,
                target.revision,
                body.target.role,
                body.target.revision,
                body.direction,
            ),
        )
    elif isinstance(body, ServiceContract):
        tx.execute(
            """INSERT INTO model.binding(revision_id,role,ordinal,target_revision,direction)
            SELECT %s,role,ordinal,model_revision,'output'
            FROM jsonb_to_recordset(%s) AS p(role text,ordinal bigint,model_revision uuid)""",
            (target.revision, Jsonb([p.model_dump(mode="json") for p in body.ports])),
        )
