"""M07 不可变清单、发布选择与历史查证。数据集采用次序不参与供应解析。"""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import Field, StrictBool, model_validator

from ..model.changes import TimePoint
from ..model.descriptor import Name, Port, Spec
from ..storage import ReadError
from .products import DatasetRef, Version


class VersionTarget(Spec):
    kind: Literal["asset", "product"]
    ref: UUID
    version: Version


type ReleaseTarget = DatasetRef | VersionTarget


class SupplyScope(Spec):
    key: Name
    recipient: Name
    valid_until: TimePoint | None = None


class ContentPin(Spec):
    content: UUID
    virtual: StrictBool = False
    representation: UUID | None = None
    retain_until: TimePoint | None = None

    @model_validator(mode="after")
    def term(self) -> Self:
        if self.virtual and (self.representation or self.retain_until):
            raise ValueError("virtual content cannot pin a physical copy")
        if self.representation and not self.retain_until:
            raise ValueError("representation requires retention term")
        return self


class CandidateItem(ContentPin):
    port: Name | None = None


class ReleaseCandidate(Spec):
    target: ReleaseTarget
    supply: SupplyScope
    expected_selection: UUID | None
    items: tuple[CandidateItem, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def ports(self) -> Self:
        if self.target.kind == "dataset":
            if len(self.items) != 1 or self.items[0].port is not None:
                raise ValueError("one dataset content required")
        elif any(not i.port for i in self.items) or len(
            {i.port for i in self.items}
        ) != len(self.items):
            raise ValueError("distinct named ports required")
        return self


class ReleaseItem(ContentPin, Port):
    dataset: UUID
    partition_key: str
    model_revision: UUID
    requirement: UUID


class ReleaseManifest(Spec):
    release: UUID
    target: ReleaseTarget
    supply: SupplyScope
    purpose: Name
    expected_selection: UUID | None
    items: tuple[ReleaseItem, ...]


class PreparedRelease(Spec):
    manifest: ReleaseManifest
    missing: dict[UUID, tuple[str, ...]]


class ReleaseEvidence(Spec):
    content: UUID
    decision: UUID
    judgment: UUID | None
    approval: UUID | None


class ReleaseSelection(Spec):
    manifest: ReleaseManifest
    selection: UUID
    previous: UUID | None
    number: int
    approval: Name
    decision: UUID
    effective_at: datetime
    effective_until: datetime | None
    evidence: tuple[ReleaseEvidence, ...]


def prepare(tx, candidate, purpose, items, decision):
    target = candidate.target
    scope = candidate.supply
    asset = target.kind == "asset"
    product = target.kind == "product"
    ref = tx.execute(
        """INSERT INTO service.release(dataset_id,asset_id,asset_version,product_id,service_version,
        purpose,recipient,scope_key,valid_until,expected_selection,prepared_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (
            target.ref if target.kind == "dataset" else None,
            target.ref if asset else None,
            target.version if asset else None,
            target.ref if product else None,
            target.version if product else None,
            purpose,
            scope.recipient,
            scope.key,
            scope.valid_until,
            candidate.expected_selection,
            decision,
        ),
    ).fetchone()[0]
    tx.execute(
        """INSERT INTO service.release_item(release_id,item,port,role_key,ordinal,dataset_id,partition_key,
            content_id,model_revision,requirement_id,representation_id,retain_until)
        SELECT %s,n-1,p.port,p.role,p.ordinal,p.dataset,p.partition_key,p.content,p.model_revision,p.requirement,
               p.representation,p.retain_until
        FROM jsonb_array_elements(%s) WITH ORDINALITY AS a(entry,n)
        CROSS JOIN LATERAL jsonb_to_record(entry) AS p(port text,role text,ordinal bigint,dataset uuid,
            partition_key text,content uuid,model_revision uuid,requirement uuid,representation uuid,retain_until timestamptz)""",
        (ref, Jsonb([i.model_dump(mode="json") for i in items])),
    )
    return ReleaseManifest(
        release=ref,
        target=target,
        purpose=purpose,
        supply=scope,
        expected_selection=candidate.expected_selection,
        items=items,
    )


def manifest(tx, domain, ref, purpose):
    row = tx.execute(
        """SELECT r.target_kind,r.target_id,coalesce(r.asset_version,r.service_version),
               r.scope_key,r.recipient,r.valid_until,r.expected_selection
        FROM service.release r JOIN governance.audit a ON a.id=r.prepared_by
        WHERE r.id=%s AND r.purpose=%s AND a.identity_context->>'organization'=%s AND a.domain_key=%s""",
        (ref, purpose, domain.organization, domain.key),
    ).fetchone()
    if not row:
        raise ReadError("not_found")
    kind, target, version, key, recipient, until, expected = row
    items = tx.execute(
        """SELECT port,role_key,ordinal,dataset_id,partition_key,content_id,model_revision,requirement_id,
                       representation_id,retain_until,
                       EXISTS (SELECT 1 FROM storage.revision v WHERE v.id=i.content_id AND v.virtual_calculation IS NOT NULL)
                       FROM service.release_item i WHERE release_id=%s ORDER BY item""",
        (ref,),
    )
    return ReleaseManifest(
        release=ref,
        target=VersionTarget(kind=kind, ref=target, version=version)
        if version
        else DatasetRef(kind=kind, ref=target),
        purpose=purpose,
        supply=SupplyScope(key=key, recipient=recipient, valid_until=until),
        expected_selection=expected,
        items=tuple(
            ReleaseItem(
                port=p,
                role=r,
                ordinal=n,
                dataset=d,
                partition_key=k,
                content=c,
                model_revision=m,
                requirement=q,
                representation=b,
                retain_until=t,
                virtual=virtual,
            )
            for p, r, n, d, k, c, m, q, b, t, virtual in items
        ),
    )


def head(tx, target, purpose, recipient):
    """当前范围只按稳定目标、用途和明确接收方定位。到期后不自动恢复更早清单。"""
    row = tx.execute(
        """SELECT CASE WHEN active THEN id END,number,CASE WHEN active THEN release_id END,
            CASE WHEN active THEN scope_key END FROM service.supply_head
        WHERE target_kind=%s AND target_id=%s AND purpose=%s AND recipient=%s""",
        (target.kind, target.ref, purpose, recipient),
    ).fetchone()
    return row or (None, 0, None, None)


def check_previous(tx, target, purpose, supply, expected, at):
    previous, number, _, key = head(tx, target, purpose, supply.recipient)
    if supply.valid_until and supply.valid_until <= at:
        raise ReadError("release_expired")
    if previous and supply.key != key:
        raise ReadError("scope_conflict")
    if previous != expected:
        raise ReadError("selection_conflict")
    return number


def select(tx, document, expected, approval, decision, evidence, at):
    # 与撤候选、停止前次选择依次裁定。等待结束后再用新语句读取当前依据。
    tx.execute("SELECT FROM service.release WHERE id=%s FOR SHARE", (document.release,))
    if expected:
        tx.execute("SELECT FROM service.selection WHERE id=%s FOR SHARE", (expected,))
    if tx.execute(
        "SELECT 1 FROM service.supply_stop WHERE release_id=%s AND selection_id IS NULL",
        (document.release,),
    ).fetchone():
        raise ReadError("target_stopped")
    # 首选只能基于候选声明的前态。已签清单可以重新选择，但须另给当前前态。
    if (
        expected != document.expected_selection
        and not tx.execute(
            "SELECT 1 FROM service.selection WHERE release_id=%s LIMIT 1",
            (document.release,),
        ).fetchone()
    ):
        raise ReadError("selection_conflict")
    number = (
        check_previous(
            tx, document.target, document.purpose, document.supply, expected, at
        )
        + 1
    )
    row = tx.execute(
        """INSERT INTO service.selection(release_id,target_kind,target_id,purpose,recipient,scope_key,
                    number,previous_id,approval,effective_at,decision_id,evidence)
        SELECT id,target_kind,target_id,purpose,recipient,scope_key,%s,%s,%s,%s,%s,%s
        FROM service.release WHERE id=%s
        ON CONFLICT (target_kind,target_id,purpose,recipient,number) DO NOTHING RETURNING id""",
        (
            number,
            expected,
            approval,
            at,
            decision,
            Jsonb([e.model_dump(mode="json") for e in evidence]),
            document.release,
        ),
    ).fetchone()
    if not row:
        raise ReadError("selection_conflict")
    return ReleaseSelection(
        manifest=document,
        selection=row[0],
        previous=expected,
        number=number,
        approval=approval,
        decision=decision,
        effective_at=at,
        effective_until=document.supply.valid_until,
        evidence=evidence,
    )


def lookup(tx, document, previous, approval):
    rows = tx.execute(
        """SELECT s.id,s.number,s.decision_id,s.effective_at,s.evidence,
                 least(r.valid_until,n.effective_at,z.effective_at)
        FROM service.selection s JOIN service.release r ON r.id=s.release_id
        LEFT JOIN service.selection n ON n.previous_id=s.id
        LEFT JOIN service.supply_stop z ON z.selection_id=s.id
        WHERE s.release_id=%s AND s.previous_id IS NOT DISTINCT FROM %s::uuid AND s.approval=%s LIMIT 2""",
        (document.release, previous, approval),
    ).fetchall()
    if len(rows) != 1:
        raise ReadError("not_found")
    ref, number, decision, at, evidence, until = rows[0]
    return ReleaseSelection(
        manifest=document,
        selection=ref,
        previous=previous,
        number=number,
        approval=approval,
        decision=decision,
        effective_at=at,
        effective_until=until,
        evidence=evidence,
    )


class SupplyStop(Spec):
    release: UUID
    selection: UUID | None
    scope_key: str
    recipient: str
    purpose: str
    decision: UUID
    effective_at: datetime
    allow_prepared: bool


def stop(tx, doc, selection, decision, allow_prepared):
    if selection:
        tx.execute(
            "SELECT FROM service.selection WHERE id=%s AND release_id=%s FOR NO KEY UPDATE",
            (selection, doc.release),
        )
        current, _, ref, _ = head(tx, doc.target, doc.purpose, doc.supply.recipient)
        if (current, ref) != (selection, doc.release):
            raise ReadError("selection_conflict")
    else:
        tx.execute(
            "SELECT FROM service.release WHERE id=%s FOR NO KEY UPDATE", (doc.release,)
        )
        if tx.execute(
            "SELECT 1 FROM service.selection WHERE release_id=%s LIMIT 1",
            (doc.release,),
        ).fetchone():
            raise ReadError("selection_conflict")
    row = tx.execute(
        """INSERT INTO service.supply_stop(release_id,selection_id,decision_id,allow_prepared)
        VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING effective_at""",
        (doc.release, selection, decision, allow_prepared),
    ).fetchone()
    if not row:
        raise ReadError("target_stopped")
    return SupplyStop(
        release=doc.release,
        selection=selection,
        decision=decision,
        scope_key=doc.supply.key,
        recipient=doc.supply.recipient,
        purpose=doc.purpose,
        effective_at=row[0],
        allow_prepared=allow_prepared,
    )


def can_send(tx, selection, prepared):
    # 交接登记及每个可中止边界都与停止决定排序。传输时不占用事务。
    tx.execute("SELECT FROM service.selection WHERE id=%s FOR SHARE", (selection,))
    return (
        tx.execute(
            """SELECT FROM service.selection s JOIN service.release r ON r.id=s.release_id
        WHERE s.id=%s AND (r.valid_until IS NULL OR r.valid_until>statement_timestamp())
          AND (EXISTS (SELECT FROM service.supply_head h WHERE h.id=s.id AND h.active
                          AND (h.target_kind,h.target_id,h.purpose,h.recipient)=(s.target_kind,s.target_id,s.purpose,s.recipient))
            OR (%s AND EXISTS (SELECT FROM service.supply_stop z WHERE z.selection_id=s.id AND z.allow_prepared)))""",
            (selection, prepared),
        ).fetchone()
        is not None
    )


def active_targets(tx, ctx, targets):
    if not targets:
        return targets
    rows = tx.execute(
        """SELECT h.target_kind,h.target_id,h.scope_key FROM service.supply_head h
        WHERE h.active AND h.target_id=ANY(%s::uuid[]) AND h.purpose=%s AND h.recipient=%s""",
        ([t["ref"] for t in targets], ctx.purpose, ctx.identity.response_recipient),
    )
    active = {(kind, str(ref)): key for kind, ref, key in rows}
    return [
        {"kind": t["kind"], "ref": t["ref"]}
        for t in targets
        if active.get((t["kind"], t["ref"])) in t["keys"]
    ]


def stop_restricted(tx, start, scope, decision, effective):
    """禁令完全覆盖各端才结束整条选择。局部禁令由实际依赖与发送复核执行。"""
    if scope.subject or scope.path or scope.position is not None:
        return
    match = {
        "dataset": "i.dataset_id=%(ref)s",
        "content": "i.content_id=%(ref)s",
        "mapping": """EXISTS (SELECT FROM service.product_port p
            WHERE (p.product_id,p.version,p.port)=(r.product_id,r.service_version,i.port)
              AND p.mapping_revision=%(ref)s)""",
        "source": """EXISTS (SELECT FROM storage.required_sources(i.content_id) p
           JOIN ingestion.submission sub ON sub.id=p.submission_id WHERE sub.source_id=%(ref)s
           AND (%(binding)s::bigint IS NULL OR sub.binding_revision=%(binding)s))""",
        "submission": """EXISTS (SELECT FROM storage.required_sources(i.content_id) p
           WHERE p.submission_id=%(ref)s)""",
    }[start.kind]
    rows = tx.execute(
        f"""SELECT s.id FROM service.supply_head h JOIN service.selection s ON s.id=h.id
        JOIN service.release r ON r.id=h.release_id
        WHERE h.active AND (%(purpose)s::text IS NULL OR h.purpose=%(purpose)s)
          AND NOT EXISTS (SELECT FROM service.release_item i WHERE i.release_id=h.release_id AND NOT ({match}))
        ORDER BY s.id FOR NO KEY UPDATE OF s""",
        {"ref": start.ref, "binding": start.binding, "purpose": scope.purpose},
    )
    ids = [row[0] for row in rows]
    if ids:
        # 与已提交的切换或主动停供协调，旧决定不追随另一份清单。
        tx.execute(
            """INSERT INTO service.supply_stop(release_id,selection_id,decision_id,effective_at)
            SELECT release_id,id,%s,%s FROM service.supply_head WHERE active AND id=ANY(%s::uuid[])""",
            (decision, effective, ids),
        )
