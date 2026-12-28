"""U08 回传与实发分别核实。交付详情只附经核准的层级和缺口。"""

from dataclasses import asdict
from typing import Annotated, Literal
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import Field, TypeAdapter, ValidationError, model_validator

from . import datasets, ingestion, operations_maintenance, queries, storage
from .access import expand, origin
from .governance.policy import Target, Use
from .governance.records import (
    Denied,
    authorized_transaction,
    decide_use,
    projection_grants,
    recheck,
    require,
)
from .model.changes import Index, TimePoint
from .model.descriptor import Name, Path, Record, Spec
from .runtime import RuntimeConflict
from .sources import Sources, SourceTarget

Level = Literal["L0", "L1", "L2", "L3"]


class FeedbackSummary(Spec):
    commitment: Level
    verified: list[Level]
    missing: list[Level]


class Terms(Spec):
    source: UUID
    binding: Index
    issuer: Name
    path: Path
    level: Level
    basis: Name
    window_start: TimePoint | None = None
    window_end: TimePoint | None = None

    @model_validator(mode="after")
    def agreed_window(self):
        if self.window_start is None and self.window_end is None:
            return self
        if (
            self.level != "L3"
            or self.window_start is None
            or self.window_end is None
            or self.window_start >= self.window_end
        ):
            raise ValueError("invalid_window")
        return self


class Item(Spec):
    position: Index
    path: Path


class Observation(Spec):
    delivery_ref: UUID
    recipient: Name
    versions: tuple[UUID, ...] = Field(min_length=1)
    start: Index
    end: Index
    observed_at: TimePoint
    basis: Name

    @model_validator(mode="after")
    def range_valid(self):
        if self.end < self.start:
            raise ValueError("invalid_range")
        return self


class Confirmation(Observation):
    kind: Literal["receipt", "use"]


class Outcome(Observation):
    kind: Literal["outcome"]
    use_ref: UUID
    window_start: TimePoint
    window_end: TimePoint
    result: object

    @model_validator(mode="after")
    def period(self):
        if not self.window_start < self.window_end <= self.observed_at:
            raise ValueError("invalid_window")
        return self


class Correction(Spec):
    kind: Literal["correction"]
    dataset: UUID
    previous: UUID
    correction: UUID
    observed_at: TimePoint
    basis: Name


_MATERIAL = TypeAdapter(
    Annotated[Confirmation | Outcome | Correction, Field(discriminator="kind")]
)


def _authorize(tx, ctx, action):
    return require(tx, ctx, Use(action, Target(kind="domain")))


def _read(tx, db, ctx, submission, path, positions):
    ingestion.share_submissions(tx, [submission])
    fixed, _ = Sources(db, ctx).resolve_in(
        tx, SourceTarget(submission), (path,), None, selected=tuple(positions)
    )
    rows = storage.open_read(tx, fixed, (path,), db.settings.max_members)
    members = dict(zip(rows.positions, rows.members, strict=True))
    grant = tx.execute(
        """SELECT g.id FROM governance.audit a JOIN governance.grant_record g ON a.grant_id=g.id
           WHERE a.id=%s AND g.closed_at IS NULL AND g.valid_until>statement_timestamp()
           FOR SHARE OF g""",
        (rows.decision_ref,),
    ).fetchone()
    if not grant:
        raise RuntimeConflict("authority_changed")
    material = {}
    for position in positions:
        if position not in members:
            raise RuntimeConflict("not_found")
        raw = members[position]
        try:
            for key in path:
                raw = raw[key]
            material[position] = _MATERIAL.validate_python(raw)
        except (KeyError, TypeError, ValidationError):
            raise RuntimeConflict("invalid_material") from None
    return material, grant[0]


def _eligible(tx, ctx, deliveries):
    rows = tx.execute(
        """SELECT m.id,m.submission_id,m.position,m.path,v.read_grant
           FROM service.receipt r JOIN ingestion.material m ON m.id=r.material_id
           JOIN ingestion.material_review v ON v.material_id=m.id
           WHERE r.delivery_id=ANY(%s::uuid[])""",
        (deliveries,),
    ).fetchall()
    if not rows:
        return []
    # 同一批材料共用绑定与模型说明。逐项核对授权，保留按位置撤回的准确范围。
    domain = ingestion.domain_of(ctx)
    submissions = ingestion.get_submissions(tx, domain, {row[1] for row in rows})
    models = {
        ref: ingestion.inspect_input(tx, domain, ref)
        for ref in {item.binding.contract for item in submissions.values()}
    }
    inputs = []
    for _, submission, position, path, _ in rows:
        item = submissions[submission]
        model = models[item.binding.contract]
        use = Use(
            "project",
            Target(kind="submission", ref=submission),
            fields=expand(model, (tuple(path),)),
            positions=(position,),
            binding_revision=item.binding.revision,
            input_positions=(position,),
        )
        inputs.append((use, origin(item, model)))
    # 原授权中的行过滤是核实依据。换权后不把新授权推断为原先观察的可见范围。
    grants = projection_grants(tx, ctx, inputs)
    return [
        material
        for (material, _, _, _, prior), current in zip(rows, grants, strict=True)
        if current == prior
    ]


def verified_levels(tx, ctx, deliveries):
    """只合并同一交付下当前仍可查证的材料。不同重发的片段不能拼作一次签收。"""
    eligible = _eligible(tx, ctx, deliveries)
    rows = tx.execute(
        """SELECT r.delivery_id,r.kind FROM service.receipt r
           JOIN service.feedback_contract c ON c.delivery_id=r.delivery_id
           WHERE r.material_id=ANY(%s::uuid[])
             AND (r.used_material IS NULL OR r.used_material=ANY(%s::uuid[]))
           GROUP BY r.delivery_id,r.kind,c.members
           HAVING range_agg(r.confirmed) @> int8range(0,c.members,'[)')""",
        (eligible, eligible),
    ).fetchall()
    levels = {"receipt": "L1", "use": "L2", "outcome": "L3"}
    verified = {}
    for delivery, kind in rows:
        verified.setdefault(delivery, set()).add(levels[kind])
    return verified


def evidence(tx, ctx, delivery_ref, *, complete, required=False):
    """只在原交付已获准查证后调用，不返回来件、来源、位置或被拒原因。"""
    row = tx.execute(
        """SELECT c.level FROM service.feedback_contract c
           JOIN service.handoff h ON h.id=c.delivery_id
           JOIN governance.audit a ON a.id=h.disclosure_id
           WHERE h.id=%s AND a.identity_context=%s AND a.domain_key=%s
             AND h.purpose=%s AND h.recipient=%s""",
        (
            delivery_ref,
            Jsonb(asdict(ctx.identity)),
            ctx.domain,
            ctx.purpose,
            ctx.identity.response_recipient,
        ),
    ).fetchone()
    if not row:
        if required:
            raise RuntimeConflict("not_found")
        return {}
    try:
        decide_use(tx, ctx, Use("review_feedback", Target(kind="domain")))
    except Denied as failure:
        if required:
            failure.visible = False
            raise
        return {}
    (level,) = row
    verified = []
    if complete:
        verified.append("L0")
        verified.extend(
            sorted(verified_levels(tx, ctx, [delivery_ref]).get(delivery_ref, ()))
        )
    needed = ("L0", "L1", "L2", "L3")[: int(level[1]) + 1]
    return {
        "commitment": level,
        "verified": verified,
        "missing": [v for v in needed if v not in verified],
    }


def require_binding(tx, ctx, terms):
    binding, _ = ingestion.current_binding(tx, ingestion.domain_of(ctx), terms.source)
    if binding.revision != terms.binding:
        raise RuntimeConflict("binding_conflict")
    return binding


def validate_terms(tx, ctx, terms):
    binding = require_binding(tx, ctx, terms)
    model = ingestion.inspect_input(tx, ingestion.domain_of(ctx), binding.contract)
    # 一个位置和一条路径须能指向单份材料。不能穿过未指明元素的数组。
    fields = model.descriptor.fields
    for part in terms.path:
        if part not in fields or not isinstance(fields[part].value, Record):
            raise RuntimeConflict("invalid_material")
        fields = fields[part].value.fields
    proof = Outcome if terms.level == "L3" else Confirmation
    if (
        any(
            name not in fields and field.alias not in fields
            for name, field in proof.model_fields.items()
        )
        or fields["versions"].value.type != "array"
    ):
        raise RuntimeConflict("invalid_material")


def bind_in(tx, ref, terms, versions, members, decision):
    if not tx.execute(
        """INSERT INTO service.feedback_contract
              (delivery_id,level,source_id,binding_revision,issuer,path,versions,members,basis,decision_id,
               window_start,window_end)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT DO NOTHING RETURNING delivery_id""",
        (
            ref,
            terms.level,
            terms.source,
            terms.binding,
            terms.issuer,
            list(terms.path),
            versions,
            members,
            terms.basis,
            decision,
            terms.window_start,
            terms.window_end,
        ),
    ).fetchone():
        raise RuntimeConflict("feedback_already_bound")
    return {
        "deliveryRef": ref,
        "level": terms.level,
        "versions": versions,
        "members": members,
    }


def _versions(detail):
    if detail.get("supplySelection"):
        return [detail["supplySelection"]]
    if detail.get("processing"):
        # 现场处理和结果领取均以这次不可变的交接清单指明提供端、范围与输入。
        return [detail["deliveryRef"]]
    if detail.get("contents"):
        return [UUID(str(item["content"])) for item in detail["contents"]]
    return [detail["target"].ref]


def _bind_delivery(tx, ctx, ref, terms, *, before_send):
    decision = _authorize(tx, ctx, "review_feedback")
    if ref is None:
        raise RuntimeConflict("delivery_unconfirmed")
    detail = queries.verify_in(tx, ctx, ref)
    if not before_send and detail["observation"] != "complete":
        raise RuntimeConflict("delivery_unconfirmed")
    validate_terms(tx, ctx, terms)
    count = detail["authorizedMembers" if before_send else "providedMembers"]
    return bind_in(tx, ref, terms, _versions(detail), count, decision)


def journal(ctx, terms):
    """供普通交接在原事务内固定回传要求。没有条款时沿用原有交接。"""
    if terms is None:
        return None

    def prepare(tx, ref):
        _bind_delivery(tx, ctx, ref, terms, before_send=True)

    return prepare


def recheck_delivery(tx, ctx, ref):
    """发头和放行正文前检查原约定仍可履行，不能改用新来源或新绑定。"""
    use = Use("review_feedback", Target(kind="domain"))
    decision = decide_use(tx, ctx, use)
    recheck(tx, ctx, use, decision, ())
    if not tx.execute(
        """SELECT c.source_id FROM service.feedback_contract c
           WHERE c.delivery_id=%s AND NOT EXISTS (
               SELECT FROM ingestion.binding b WHERE b.source_id=c.source_id
                 AND b.revision>c.binding_revision)""",
        (ref,),
    ).fetchone():
        raise Denied(use, "binding_conflict")
    queries.verify_in(tx, ctx, ref)


def bind(db, ctx, ref, terms, confirm):
    with authorized_transaction(db, ctx) as tx:
        return confirm(_bind_delivery(tx, ctx, ref, terms, before_send=False))


def stage(db, ctx, submission, items, confirm):
    with authorized_transaction(db, ctx) as tx:
        decision = _authorize(tx, ctx, "submit_feedback")
        verified = {}
        for path in dict.fromkeys(item.path for item in items):
            positions = [item.position for item in items if item.path == path]
            verified[path], _ = _read(tx, db, ctx, submission, path, positions)
        result = []
        for item in items:
            material = verified[item.path][item.position]
            keys = (submission, item.position, list(item.path), ctx.purpose)
            row = tx.execute(
                """INSERT INTO ingestion.material(submission_id,position,path,purpose,kind,submitted_by)
                   VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
                (*keys, material.kind, decision),
            ).fetchone()
            if not row:
                row = tx.execute(
                    """SELECT id FROM ingestion.material
                       WHERE submission_id=%s AND position=%s AND path=%s AND purpose=%s""",
                    keys,
                ).fetchone()
            result.append(
                {
                    "materialRef": row[0],
                    "position": item.position,
                    "kind": material.kind,
                }
            )
        return confirm({"items": result})


def _verify_receipt(tx, ctx, ref, proof, submission, path):
    detail = queries.verify_in(tx, ctx, proof.delivery_ref)
    if detail["observation"] != "complete":
        raise RuntimeConflict("delivery_unconfirmed")
    contract = tx.execute(
        """SELECT c.versions,c.members,s.received_at,c.window_start,c.window_end
           FROM service.feedback_contract c JOIN ingestion.submission s
             ON (s.source_id,s.binding_revision,s.subject)=(c.source_id,c.binding_revision,c.issuer)
           WHERE s.id=%s AND c.delivery_id=%s AND c.path=%s""",
        (submission, proof.delivery_ref, path),
    ).fetchone()
    if not contract:
        raise RuntimeConflict("evidence_not_bound")
    versions, members, received, window_start, window_end = contract
    confirmed = detail["confirmedAt"]
    if "file" in detail:
        # 重传同一卷会更新最近实发时点，不能据此否认整份文件首次发齐后的签收。
        confirmed = tx.execute(
            """SELECT max(first_sent) FROM (
                SELECT min(confirmed_at) AS first_sent FROM service.file_attempt
                WHERE delivery_id=%s AND confirmed_at IS NOT NULL GROUP BY volume
            ) AS volumes""",
            (proof.delivery_ref,),
        ).fetchone()[0]
    if (
        proof.recipient != ctx.identity.response_recipient
        or list(proof.versions) != versions
        or not confirmed <= proof.observed_at <= received
        or proof.end > members
        or (members and proof.start == proof.end)
    ):
        raise RuntimeConflict("evidence_mismatch")
    usage = first = last = None
    if isinstance(proof, Outcome):
        usage, first, last = proof.use_ref, proof.window_start, proof.window_end
        if window_start is not None and not window_start <= first < last <= window_end:
            raise RuntimeConflict("outside_agreed_window")
        if (
            usage not in _eligible(tx, ctx, [proof.delivery_ref])
            or tx.execute(
                """SELECT FROM service.receipt WHERE material_id=%s AND kind='use'
               AND delivery_id=%s AND observed_at<=%s AND confirmed @> int8range(%s,%s,'[)')""",
                (usage, proof.delivery_ref, first, proof.start, proof.end),
            ).fetchone()
            is None
        ):
            raise RuntimeConflict("use_unproven")
    tx.execute(
        """INSERT INTO service.receipt
              (material_id,delivery_id,kind,observed_at,confirmed,used_material,window_start,window_end)
           VALUES (%s,%s,%s,%s,int8range(%s,%s,'[)'),%s,%s,%s)""",
        (
            ref,
            proof.delivery_ref,
            proof.kind,
            proof.observed_at,
            proof.start,
            proof.end,
            usage,
            first,
            last,
        ),
    )
    return {
        "deliveryRef": proof.delivery_ref,
        "feedback": evidence(tx, ctx, proof.delivery_ref, complete=True, required=True),
    }


def _impact(tx, db, ctx, proof, selection=None):
    try:
        decide_use(tx, ctx, Use("inspect_work", Target(kind="domain")))
    except Denied:
        return {}
    args = (tx, ctx, proof.previous, db.settings.max_members)
    result = {"impact": operations_maintenance.affected(*args)}
    if selection:
        result["refreshed"] = operations_maintenance.affected(
            *args, replacement=selection
        )
    return result


def _correction(tx, db, ctx, ref, proof, candidate, decision, grant):
    incoming = ingestion.get_submissions(
        tx, ingestion.domain_of(ctx), {proof.correction}, adopting=bool(candidate)
    )[proof.correction]
    if candidate:
        if (
            candidate.correction != proof.correction
            or candidate.expected_selection != proof.previous
        ):
            raise RuntimeConflict("evidence_mismatch")
        row = tx.execute(
            """SELECT r.assessment_id,v.read_grant FROM ingestion.correction_review r
               JOIN ingestion.material_review v USING(material_id)
               LEFT JOIN ingestion.correction_adoption a USING(material_id)
               WHERE r.material_id=%s AND r.previous_id=%s AND r.correction_id=%s
                 AND a.adoption_id IS NULL""",
            (ref, proof.previous, proof.correction),
        ).fetchone()
        if row is None:
            raise RuntimeConflict("correction_not_pending")
        assessment_id, read_grant = row
        if grant != read_grant:
            raise RuntimeConflict("not_found")
        datasets.verify_correction_in(
            tx,
            ctx,
            proof.dataset,
            proof.correction,
            proof.previous,
            assessment_id,
            None,
        )
    assessment = datasets.assess_in(
        tx, ctx, proof.dataset, incoming, db.settings.max_members, request=candidate
    )
    if candidate:
        tx.execute(
            """INSERT INTO ingestion.correction_adoption(material_id,adoption_id,decision_id)
               VALUES (%s,%s,%s)""",
            (ref, assessment.selection, decision),
        )
        return {"adoption": assessment} | _impact(tx, db, ctx, proof)
    if assessment.selection != proof.previous:
        raise RuntimeConflict("selection_conflict")
    if assessment.pending:
        raise RuntimeConflict("correction_unresolved")
    tx.execute(
        """INSERT INTO ingestion.correction_review(material_id,correction_id,previous_id,assessment_id)
           VALUES (%s,%s,%s,%s)""",
        (ref, proof.correction, proof.previous, assessment.audit_ref),
    )
    return {"previous": proof.previous, "assessment": assessment.audit_ref}


def _material(tx, db, ctx, ref, *, change):
    row = tx.execute(
        """SELECT m.submission_id,m.position,m.path,s.received_at FROM ingestion.material m
           JOIN ingestion.submission s ON s.id=m.submission_id
           JOIN governance.audit a ON a.id=m.submitted_by
           WHERE m.id=%s AND m.purpose=%s AND a.domain_key=%s
             AND a.identity_context->>'organization'=%s"""
        + (" FOR UPDATE OF m" if change else " FOR SHARE OF m"),
        (ref, ctx.purpose, ctx.domain, ctx.identity.organization),
    ).fetchone()
    if not row:
        raise RuntimeConflict("not_found")
    submission, position, path, received = row
    proofs, grant = _read(tx, db, ctx, submission, tuple(path), [position])
    return submission, path, received, proofs[position], grant


def inspect(db, ctx, ref):
    with authorized_transaction(db, ctx) as tx:
        _authorize(tx, ctx, "review_feedback")
        _, _, _, proof, grant = _material(tx, db, ctx, ref, change=False)
        status = {"materialRef": ref, "kind": proof.kind, "status": "pending"}
        row = tx.execute(
            """SELECT r.accepted,r.reviewed_at,r.read_grant,c.previous_id,
                      c.assessment_id,a.adoption_id
               FROM ingestion.material_review r
               LEFT JOIN ingestion.correction_review c USING(material_id)
               LEFT JOIN ingestion.correction_adoption a USING(material_id)
               WHERE r.material_id=%s""",
            (ref,),
        ).fetchone()
        if not row:
            return status
        accepted, at, read_grant, previous, assessment, selection = row
        if grant != read_grant:
            raise RuntimeConflict("not_found")
        status.update(status="verified" if accepted else "rejected", reviewedAt=at)
        if isinstance(proof, Observation):
            detail = queries.verify_in(tx, ctx, proof.delivery_ref)
            if accepted:
                status.update(
                    deliveryRef=proof.delivery_ref,
                    feedback=evidence(
                        tx,
                        ctx,
                        proof.delivery_ref,
                        complete=detail["observation"] == "complete",
                        required=True,
                    ),
                )
            return status
        if not accepted:
            decide_use(tx, ctx, Use("adopt", Target(kind="dataset", ref=proof.dataset)))
            return status
        datasets.verify_correction_in(
            tx, ctx, proof.dataset, proof.correction, previous, assessment, selection
        )
        status.update(previous=previous, assessment=assessment)
        if selection:
            status.update(status="adopted", selectionRef=selection)
        return status | _impact(tx, db, ctx, proof, selection)


def review_in(tx, db, ctx, ref, action, basis, candidate=None, *, subscription=None):
    decision = _authorize(tx, ctx, "review_feedback")
    submission, path, received, proof, grant = _material(tx, db, ctx, ref, change=True)
    if subscription and (
        not isinstance(proof, Observation)
        or not tx.execute(
            "SELECT delivery_id FROM service.subscription_batch WHERE subscription_id=%s AND delivery_id=%s",
            (subscription, proof.delivery_ref),
        ).fetchone()
    ):
        raise RuntimeConflict("not_found")
    if candidate and not isinstance(proof, Correction):
        raise RuntimeConflict("correction_required")
    if (
        not candidate
        and not tx.execute(
            """INSERT INTO ingestion.material_review(material_id,accepted,basis,decision_id,read_grant)
           VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING material_id""",
            (ref, action == "verify", basis, decision, grant),
        ).fetchone()
    ):
        if subscription and ref in _eligible(tx, ctx, [proof.delivery_ref]):
            queries.verify_in(tx, ctx, proof.delivery_ref)
            return {"deliveryRef": proof.delivery_ref}
        raise RuntimeConflict("review_conflict")
    result = {"materialRef": ref, "kind": proof.kind, "action": action}
    if action == "reject":
        if isinstance(proof, Correction):
            decide_use(tx, ctx, Use("adopt", Target(kind="dataset", ref=proof.dataset)))
        else:
            queries.verify_in(tx, ctx, proof.delivery_ref)
        return result
    if proof.observed_at > received:
        raise RuntimeConflict("observation_after_receipt")
    if isinstance(proof, Correction):
        return result | _correction(tx, db, ctx, ref, proof, candidate, decision, grant)
    return result | _verify_receipt(tx, ctx, ref, proof, submission, path)


def review(db, ctx, ref, body, confirm):
    with authorized_transaction(db, ctx) as tx:
        return confirm(
            review_in(tx, db, ctx, ref, body.action, body.basis, body.candidate)
        )
