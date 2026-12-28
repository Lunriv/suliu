"""管理来源绑定、核对送达身份，并对整批数据进行对账。"""

import json
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from hashlib import sha256
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from .context import RequestContext
from .database import Session
from .model.changes import Change, Occurrence, SourceRef, apply_patch, validate_changes
from .model.observations import FieldMapping, SchemaObservation
from .model.registry import (
    Domain,
    ResolvedModel,
    admit_new_use,
    ensure_domain,
    resolve_model,
)
from .model.segments import Segment
from .model.validation import Issue, validate_shape


class IntakeError(Exception):
    pass


@dataclass(frozen=True)
class Binding:
    source: UUID
    revision: int
    contract: UUID
    effective_at: datetime


@dataclass(frozen=True)
class Batch:
    received: int
    expected: int | None
    conflicts: tuple[Issue, ...] = ()
    unknown: tuple[Issue, ...] = ()

    @property
    def valid(self) -> tuple[int, ...]:
        excluded = {issue.member for issue in (*self.conflicts, *self.unknown)}
        return tuple(i for i in range(self.received) if i not in excluded)

    @property
    def coverage(self) -> str:
        if self.conflicts or self.unknown:
            return "partial"
        if self.expected is None:
            return "unknown"
        return "complete" if self.received == self.expected else "partial"

    @property
    def missing(self) -> int | None:
        return None if self.expected is None else max(0, self.expected - self.received)

    @property
    def excess(self) -> int | None:
        return None if self.expected is None else max(0, self.received - self.expected)


@dataclass(frozen=True)
class Submission:
    id: UUID
    binding: Binding
    batch: Batch
    change: Change | None = None
    patch_paths: tuple[tuple[str, ...], ...] = ()
    originals: tuple[dict, ...] = ()

    @property
    def records(self):
        return self.change is None or self.change.action == "append"


def evidence(ctx: RequestContext, basis: str) -> Jsonb:
    return Jsonb(
        {
            "basis": basis,
            "identity": asdict(ctx.identity),
            "purpose": ctx.purpose,
            "scope": ctx.scope,
        }
    )


def domain_of(ctx: RequestContext) -> Domain:
    return Domain(ctx.identity.organization, ctx.domain)


def observe_schema(tx, ctx, basis, observation: SchemaObservation):
    ensure_domain(tx, domain_of(ctx), basis)
    fields = [
        f.model_dump(mode="json", by_alias=True, exclude_none=True)
        for f in observation.fields
    ]
    return tx.execute(
        """INSERT INTO ingestion.schema_observation
             (domain_id,namespace,object_key,kind,native_id,observed_at,coverage,
              fields,limitations,evidence)
           SELECT id,%s,%s,%s,%s,%s,%s,%s,%s,%s FROM model.domain
           WHERE organization=%s AND domain_key=%s
           RETURNING id,recorded_at""",
        (
            observation.namespace,
            observation.object_key,
            observation.kind,
            observation.native_id,
            observation.observed_at,
            observation.coverage,
            Jsonb(fields),
            Jsonb(observation.limitations),
            evidence(ctx, basis),
            ctx.identity.organization,
            ctx.domain,
        ),
    ).fetchone()


def get_observations(tx, domain, refs):
    rows = tx.execute(
        """SELECT o.id,o.recorded_at,o.namespace,o.object_key,o.kind,o.native_id,
                  o.observed_at,o.coverage,o.fields,o.limitations
           FROM ingestion.schema_observation o JOIN model.domain d ON d.id=o.domain_id
           WHERE d.organization=%s AND d.domain_key=%s AND o.id=ANY(%s::uuid[])""",
        (domain.organization, domain.key, list(refs)),
    ).fetchall()
    if len(rows) != len(set(refs)):
        raise IntakeError("not_found")
    return {
        ref: (
            recorded,
            SchemaObservation(
                namespace=namespace,
                object_key=key,
                kind=kind,
                native_id=native,
                observed_at=at,
                coverage=coverage,
                fields=fields,
                limitations=limits,
            ),
        )
        for ref, recorded, namespace, key, kind, native, at, coverage, fields, limits in rows
    }


def list_observations(tx, domain, namespace, key, history, cutoff, after, limit):
    # 外部时点决定哪份观察较新。首次查询的平台时点排除续页期间新接收的观察。
    return tx.execute(
        """WITH visible AS (
               SELECT o.id,o.recorded_at,o.namespace,o.object_key,o.kind,
                      o.observed_at,o.coverage,
                      row_number() OVER (
                          PARTITION BY o.namespace,o.kind,(o.native_id IS NULL),
                                       coalesce(o.native_id,o.object_key)
                          ORDER BY o.observed_at DESC,o.recorded_at DESC,o.id DESC
                      ) AS version
               FROM ingestion.schema_observation o JOIN model.domain d ON d.id=o.domain_id
               WHERE d.organization=%(org)s AND d.domain_key=%(domain)s
                 AND (%(ns)s::text IS NULL OR o.namespace=%(ns)s)
                 AND o.recorded_at<=coalesce(%(cutoff)s::timestamptz,statement_timestamp())
           ), chosen AS (
               SELECT * FROM visible WHERE (%(history)s OR version=1)
                 AND (%(key)s::text IS NULL OR object_key=%(key)s)
           )
           SELECT id,recorded_at,namespace,object_key,kind,observed_at,coverage,
                  coalesce(%(cutoff)s::timestamptz,statement_timestamp())
           FROM chosen WHERE %(after)s::uuid IS NULL OR (observed_at,recorded_at,id) <
                (SELECT observed_at,recorded_at,id FROM chosen WHERE id=%(after)s)
           ORDER BY observed_at DESC,recorded_at DESC,id DESC LIMIT %(limit)s""",
        {
            "org": domain.organization,
            "domain": domain.key,
            "ns": namespace,
            "key": key,
            "history": history,
            "cutoff": cutoff,
            "after": after,
            "limit": limit + 1,
        },
    ).fetchall()


def observation_bindings(tx, ref):
    return tx.execute(
        """SELECT l.source_id,l.binding_revision,m.target_revision,l.field_mappings
           FROM ingestion.binding_observation l JOIN ingestion.binding b
             ON (b.source_id,b.revision)=(l.source_id,l.binding_revision)
           JOIN model.binding m ON m.revision_id=b.contract_revision AND m.role='model'
           WHERE l.observation_id=%s ORDER BY b.effective_at DESC,l.source_id""",
        (ref,),
    ).fetchall()


def link_observations(
    tx: Session,
    domain: Domain,
    binding: Binding,
    model: ResolvedModel,
    refs: tuple[UUID, ...],
    mappings: tuple[FieldMapping, ...],
):
    observed = get_observations(tx, domain, refs)
    paths = {ref: {f.path for f in item.fields} for ref, (_, item) in observed.items()}
    links = {ref: [] for ref in refs}
    for link in mappings:
        try:
            paths[link.observation_ref].remove(link.path)
            model.descriptor.field(link.target)
        except KeyError:
            raise IntakeError("field_mapping_conflict") from None
        links[link.observation_ref].append({"path": link.path, "target": link.target})
    tx.execute(
        """INSERT INTO ingestion.binding_observation
               (source_id,binding_revision,observation_id,field_mappings)
           SELECT %s,%s,key::uuid,value FROM jsonb_each(%s)""",
        (
            binding.source,
            binding.revision,
            Jsonb({str(ref): values for ref, values in links.items()}),
        ),
    )


def inspect_input(tx: Session, domain: Domain, contract: UUID) -> ResolvedModel:
    model = resolve_model(tx, domain, revision=contract)
    if model.contract_revision is None:
        raise IntakeError("source_contract_required")
    return model


def register_source(
    tx: Session,
    ctx: RequestContext,
    basis: str,
    key: str,
    model: ResolvedModel,
    trusted_keys: bool,
) -> Binding:
    admit_new_use(tx, "binding", model.contract_revision, model.revision)
    row = tx.execute(
        """
        INSERT INTO ingestion.source (domain_id,source_key,protocol,trusted_keys)
        SELECT id,%s,'json',%s FROM model.domain WHERE organization=%s AND domain_key=%s
        ON CONFLICT (domain_id,source_key) DO NOTHING RETURNING id
        """,
        (key, trusted_keys, ctx.identity.organization, ctx.domain),
    ).fetchone()
    if not row:
        raise IntakeError("source_conflict")
    return _bind(tx, ctx, basis, row[0], model.contract_revision, 1)


def _bind(
    tx: Session,
    ctx: RequestContext,
    basis: str,
    source: UUID,
    contract: UUID,
    revision: int,
) -> Binding:
    row = tx.execute(
        """
        INSERT INTO ingestion.binding (source_id,revision,contract_revision,evidence)
        VALUES (%s,%s,%s,%s) ON CONFLICT (source_id,revision) DO NOTHING
        RETURNING effective_at
        """,
        (source, revision, contract, evidence(ctx, basis)),
    ).fetchone()
    if not row:
        raise IntakeError("binding_conflict")
    return Binding(source, revision, contract, row[0])


def current_binding(tx: Session, domain: Domain, source: UUID) -> tuple[Binding, bool]:
    row = tx.execute(
        """
        SELECT s.id,b.revision,b.contract_revision,b.effective_at,s.trusted_keys
        FROM ingestion.source s JOIN model.domain d ON d.id=s.domain_id
        JOIN ingestion.binding b ON s.id=b.source_id
        WHERE s.id=%s AND d.organization=%s AND d.domain_key=%s
        ORDER BY b.revision DESC LIMIT 1
        """,
        (source, domain.organization, domain.key),
    ).fetchone()
    if not row:
        raise IntakeError("not_found")
    return Binding(*row[:4]), row[4]


def share_origin(tx: Session, source: UUID, binding: int, submission: UUID):
    """交接与撤回共用不可变来源行，避免只锁旧许可时新许可绕过裁定。"""
    tx.execute(
        """SELECT 1 FROM ingestion.source s
           JOIN ingestion.binding b ON b.source_id=s.id
           JOIN ingestion.submission i ON (i.source_id,i.binding_revision)=(s.id,b.revision)
           WHERE s.id=%s AND b.revision=%s AND i.id=%s FOR SHARE OF s,b,i""",
        (source, binding, submission),
    )


def share_submissions(tx: Session, submissions: list[UUID]):
    tx.execute(
        """SELECT 1 FROM ingestion.submission i
        JOIN ingestion.source s ON s.id=i.source_id
        JOIN ingestion.binding b ON (b.source_id,b.revision)=(i.source_id,i.binding_revision)
        WHERE i.id=ANY(%s::uuid[]) FOR SHARE OF i,s,b""",
        (submissions,),
    )


def locate_origin(
    tx: Session,
    domain: Domain,
    kind: str,
    ref: UUID,
    binding: int | None,
    *,
    stop: bool,
):
    """在原域定位提交、特定来源绑定或整个来源。仅撤回时协调相应粒度。"""
    if kind == "submission":
        sql = """SELECT b.contract_revision,i.received FROM ingestion.submission i
             JOIN ingestion.binding b ON (b.source_id,b.revision)=(i.source_id,i.binding_revision)
             JOIN ingestion.source s ON s.id=i.source_id JOIN model.domain d ON d.id=s.domain_id
             WHERE i.id=%s AND d.organization=%s AND d.domain_key=%s"""
        if stop:
            sql += " FOR NO KEY UPDATE OF i"
        row = tx.execute(sql, (ref, domain.organization, domain.key)).fetchone()
        if not row:
            raise IntakeError("not_found")
        return row
    query = """SELECT b.contract_revision FROM ingestion.source s
               JOIN model.domain d ON d.id=s.domain_id
               JOIN ingestion.binding b ON b.source_id=s.id
               WHERE s.id=%s AND d.organization=%s AND d.domain_key=%s
               AND (%s::bigint IS NULL OR b.revision=%s) LIMIT 1"""
    if stop:
        query += (
            " FOR NO KEY UPDATE OF s" if binding is None else " FOR NO KEY UPDATE OF b"
        )
    row = tx.execute(
        query, (ref, domain.organization, domain.key, binding, binding)
    ).fetchone()
    if not row:
        raise IntakeError("not_found")
    return row[0] if binding is not None else None, None


def rebind(
    tx: Session,
    ctx: RequestContext,
    basis: str,
    source: UUID,
    previous: int,
    model: ResolvedModel,
) -> Binding:
    domain = domain_of(ctx)
    binding, _ = current_binding(tx, domain, source)
    if binding.revision != previous:
        raise IntakeError("binding_conflict")
    admit_new_use(tx, "binding", model.contract_revision, model.revision)
    return _bind(tx, ctx, basis, source, model.contract_revision, previous + 1)


def reconcile_batch(
    model: ResolvedModel, members: list[Any], expected: int | None
) -> Batch:
    checked = validate_shape(model.descriptor, members)
    return Batch(
        len(members), expected, tuple(checked.conflicts), tuple(checked.unknown)
    )


def submission_origins(tx: Session, domain: Domain, refs: list[UUID]):
    """只解析已签发绑定链，不取模型正文、冲突明细或成员。"""
    rows = tx.execute(
        """
        SELECT s.id,s.source_id,b.contract_revision,m.target_revision,r.definition_id,s.binding_revision
        FROM ingestion.submission s
        JOIN ingestion.source src ON src.id=s.source_id
        JOIN model.domain d ON d.id=src.domain_id
        JOIN ingestion.binding b ON (b.source_id,b.revision)=(s.source_id,s.binding_revision)
        JOIN model.binding m ON m.revision_id=b.contract_revision AND m.role='model' AND m.ordinal=0 AND m.direction='input'
        JOIN model.revision r ON r.id=m.target_revision
        WHERE s.id=ANY(%s::uuid[]) AND d.organization=%s AND d.domain_key=%s
    """,
        (refs, domain.organization, domain.key),
    ).fetchall()
    return {row[0]: (row[1:5], row[5]) for row in rows}


def get_submission(tx: Session, domain: Domain, submission: UUID) -> Submission:
    return get_submissions(tx, domain, {submission})[submission]


def get_submissions(
    tx: Session, domain: Domain, submissions: set[UUID], *, adopting=False
) -> dict[UUID, Submission]:
    query = """
        SELECT s.id,s.source_id,s.binding_revision,b.contract_revision,b.effective_at,
               s.received,s.expected,r.conflicts,r.unknowns,s.change,r.patch_paths
        FROM ingestion.submission s
        JOIN ingestion.binding b ON (b.source_id,b.revision)=(s.source_id,s.binding_revision)
        JOIN ingestion.source src ON src.id=s.source_id
        JOIN model.domain d ON d.id=src.domain_id
        LEFT JOIN ingestion.reconciliation r ON r.submission_id=s.id
        WHERE s.id=ANY(%s::uuid[]) AND d.organization=%s AND d.domain_key=%s
        """
    if adopting:
        query += " FOR SHARE OF src,b,s"
    rows = tx.execute(
        query, (list(submissions), domain.organization, domain.key)
    ).fetchall()
    if len(rows) != len(submissions):
        raise IntakeError("not_found")

    def issues(items):
        return tuple(
            Issue(i["member"], tuple(i["path"]), i["reason"]) for i in items or ()
        )

    return {
        ref: Submission(
            ref,
            Binding(*row[:4]),
            Batch(row[4], row[5], issues(row[6]), issues(row[7])),
            Change.model_validate(row[8]) if row[8] else None,
            tuple(tuple(path) for path in row[9] or ()),
        )
        for ref, *row in rows
    }


def accept_submission(
    tx: Session,
    ctx: RequestContext,
    basis: str,
    source: UUID,
    revision: int,
    members: list[Any],
    expected: int | None,
    key: str | None,
    change: Change | None = None,
    originals: tuple[str, ...] = (),
    segment: Segment | None = None,
) -> tuple[Submission, bool]:
    """仅对协议确认的重送查原决定。返回是否需要本事务新建成员表示。"""
    domain = domain_of(ctx)
    binding, trusted = current_binding(tx, domain, source)
    if revision != binding.revision:
        old = tx.execute(
            "SELECT contract_revision FROM ingestion.binding WHERE source_id=%s AND revision=%s",
            (source, revision),
        ).fetchone()
        if not old or key is None:
            raise IntakeError("binding_conflict")
        contract = old[0]
    else:
        contract = binding.contract
    model = inspect_input(tx, domain, contract)
    policy = model.changes
    header = change.model_dump(mode="json") if change else None
    generation = (
        change.generation
        if policy and change and policy.intent_scope == "generation"
        else ""
    )
    digest = None
    if segment and key is None:
        raise IntakeError("untrusted_key")
    if key is not None:
        if not trusted:
            raise IntakeError("untrusted_key")
        # 保持成员顺序、值类型和字符串原貌，仅忽略 JSON 对象的字段排列。
        canonical = json.dumps(
            [revision, expected, members]
            + ([header] if header else [])
            + ([originals] if originals else [])
            + ([segment.model_dump(mode="json")] if segment else []),
            sort_keys=True,
            separators=(",", ":"),
        )
        digest = sha256(canonical.encode()).digest()

    if revision == binding.revision:
        created = tx.execute(
            """
            INSERT INTO ingestion.submission
                (source_id,binding_revision,subject,submission_key,content_digest,received,expected,acceptance,change,intent_generation)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (source_id,subject,intent_generation,submission_key) WHERE submission_key IS NOT NULL
            DO NOTHING RETURNING id
            """,
            (
                source,
                revision,
                ctx.identity.subject,
                key,
                digest,
                len(members),
                expected,
                evidence(ctx, basis),
                Jsonb(header) if header else None,
                generation,
            ),
        ).fetchone()
        if created:
            if bool(change) != bool(policy) or (
                change and not change.matches(policy, len(members))
            ):
                raise IntakeError("change_not_permitted")
            paths = ()
            if change:
                checked = validate_changes(model.descriptor, policy, change, members)
                batch = Batch(
                    len(members),
                    expected,
                    tuple(checked.conflicts),
                    tuple(checked.unknown),
                )
                if change.action == "patch":
                    paths = tuple(
                        sorted(
                            {
                                tuple(op["path"])
                                for i in checked.valid
                                for op in members[i]
                            }
                        )
                    )
                if policy.identity == "source_key":
                    positions = None
                    if segment:
                        # 缺段可由另一次送达补齐。未通过核对的成员仍存原件，但不占用源修订。
                        positions = set(checked.valid)
                        if change.action in ("patch", "remove"):
                            positions = {
                                i
                                for i in positions
                                if change.references[i].previous_revision is not None
                            }
                    record_revisions(
                        tx, source, created[0], model, change, members, positions
                    )
            else:
                batch = reconcile_batch(model, members, expected)
            if batch.conflicts or batch.unknown or paths:
                tx.execute(
                    """
                    INSERT INTO ingestion.reconciliation (submission_id,conflicts,unknowns,patch_paths)
                    VALUES (%s,%s,%s,%s)
                    """,
                    (
                        created[0],
                        Jsonb([asdict(i) for i in batch.conflicts]),
                        Jsonb([asdict(i) for i in batch.unknown]),
                        Jsonb(paths) if paths else None,
                    ),
                )
            return Submission(created[0], binding, batch, change, paths), True

    if key is not None:
        original = tx.execute(
            """
            SELECT id,content_digest FROM ingestion.submission
            WHERE source_id=%s AND subject=%s AND intent_generation=%s AND submission_key=%s
            """,
            (source, ctx.identity.subject, generation, key),
        ).fetchone()
        if original:
            if original[1] != digest:
                raise IntakeError("submission_conflict")
            return get_submission(tx, domain, original[0]), False
    raise IntakeError("binding_conflict")


def record_revisions(tx, source, submission, model, change, members, positions=None):
    """按源修订归并身份，保留每次送达。目标选择和送达编号不决定源事实。"""
    rows = []
    for i, (ref, member) in enumerate(zip(change.references, members, strict=True)):
        if positions is not None and i not in positions:
            continue
        full = change.action in ("append", "replace")
        claim = [
            str(model.revision),
            "record" if full else change.action,
            None if full else ref.previous_revision,
            change.valid_from,
            change.valid_until,
            member,
        ]
        rows.append(
            {
                "pos": i,
                "key": ref.source_key,
                "rev": ref.revision,
                "digest": sha256(
                    json.dumps(claim, sort_keys=True).encode()
                ).hexdigest(),
            }
        )
    records = Jsonb(rows)
    tx.execute(
        """INSERT INTO ingestion.source_revision(source_id,generation,object_key,revision)
        SELECT DISTINCT %s::uuid,%s::text,key,rev FROM jsonb_to_recordset(%s) AS x(key text,rev bigint)
        ORDER BY key,rev ON CONFLICT DO NOTHING""",
        (source, change.generation, records),
    )
    tx.execute(
        """INSERT INTO ingestion.revision_occurrence(submission_id,position,revision_id,claim_digest)
        SELECT %s,pos,r.id,decode(digest,'hex') FROM jsonb_to_recordset(%s) AS x(pos bigint,key text,rev bigint,digest text)
        JOIN ingestion.source_revision r ON r.source_id=%s AND r.generation=%s AND r.object_key=x.key AND r.revision=x.rev""",
        (submission, records, source, change.generation),
    )


def disputed(tx, submissions):
    rows = tx.execute(
        """SELECT o.submission_id,o.position FROM ingestion.revision_occurrence o
        WHERE o.submission_id=ANY(%s::uuid[]) AND EXISTS (
          SELECT 1 FROM ingestion.revision_occurrence other
          WHERE other.revision_id=o.revision_id AND other.claim_digest<>o.claim_digest)""",
        (list(submissions),),
    ).fetchall()
    return set(rows)


def confirm_revisions(tx: Session, item: Submission, positions):
    """只确认实际采用的源事实。获知区间由源事实决定，与目标换版次数无关。"""
    change = item.change
    source = item.binding.source
    replacement = change.action == "replace"
    if not change.references and not replacement:
        return
    if change.references and not isinstance(change.references[0], SourceRef):
        return
    # 同一来源代次的交叠更正在确认时依源键、修订顺序串行；同时协调冲突送达。
    previous = {
        change.references[i].source_key: change.references[i].previous_revision
        for i in positions
    }
    keys = list(previous)
    tx.execute(
        """SELECT id FROM ingestion.source_revision
        WHERE source_id=%s AND generation=%s AND (%s OR object_key=ANY(%s::text[]))
        ORDER BY object_key,revision FOR UPDATE""",
        (source, change.generation, replacement, keys),
    )
    conflicts = disputed(tx, [item.id])
    if any((item.id, i) in conflicts for i in positions):
        raise IntakeError("revision_dispute")
    if not change.valid_from:
        return
    if (
        replacement
        and tx.execute(
            "SELECT 1 FROM ingestion.recognition WHERE submission_id=%s", (item.id,)
        ).fetchone()
    ):
        return
    fresh = tx.execute(
        """SELECT r.id,r.object_key,r.revision FROM ingestion.revision_occurrence o
        JOIN ingestion.source_revision r ON r.id=o.revision_id
        WHERE o.submission_id=%s AND o.position=ANY(%s::bigint[]) AND r.recognized IS NULL""",
        (item.id, list(positions)),
    ).fetchall()
    if not fresh and not replacement:
        return
    start = datetime.fromisoformat(change.valid_from)
    end = datetime.fromisoformat(change.valid_until) if change.valid_until else None
    active = tx.execute(
        """
        SELECT p.revision_id,p.known_from,p.valid,r.object_key,r.revision
        FROM ingestion.source_period p JOIN ingestion.source_revision r ON r.id=p.revision_id
        JOIN ingestion.recognition k ON k.id=r.recognized
        JOIN ingestion.submission s ON s.id=k.submission_id
        WHERE r.source_id=%s AND r.generation=%s AND p.known_until IS NULL
          AND (r.object_key=ANY(%s::text[]) OR (%s AND (s.change->>'scope_key') IS NOT DISTINCT FROM %s::text))
          AND p.valid && tstzrange(%s,%s,'[)')""",
        (source, change.generation, keys, replacement, change.scope_key, start, end),
    ).fetchall()
    revisions = {key: n for _, key, n in fresh}
    closed = []
    for ref, known, span, key, n in active:
        if key in revisions:
            if (
                change.action == "append"
                or n >= revisions[key]
                or previous[key] is not None
                and n > previous[key]
            ):
                raise IntakeError("revision_dispute")
        elif not replacement or key in keys:
            continue
        closed.append((ref, known, span))
    k = tx.execute(
        "INSERT INTO ingestion.recognition(submission_id) VALUES (%s) RETURNING id",
        (item.id,),
    ).fetchone()[0]
    if closed:
        refs, starts, spans = zip(*closed, strict=True)
        tx.execute(
            """WITH closed AS (
            UPDATE ingestion.source_period p SET known_until=%s
            FROM unnest(%s::bigint[],%s::bigint[],%s::tstzrange[]) x(ref,k,span)
            WHERE (p.revision_id,p.known_from,p.valid)=(x.ref,x.k,x.span)
            RETURNING p.revision_id,p.valid)
            INSERT INTO ingestion.source_period(revision_id,valid,known_from)
            SELECT revision_id,unnest(tstzmultirange(valid)-tstzmultirange(tstzrange(%s,%s,'[)'))),%s
            FROM closed""",
            (k, list(refs), list(starts), list(spans), start, end, k),
        )
    if fresh:
        tx.execute(
            """WITH accepted AS (
            UPDATE ingestion.source_revision SET recognized=%s WHERE id=ANY(%s::bigint[]) RETURNING id)
            INSERT INTO ingestion.source_period(revision_id,valid,known_from)
            SELECT id,tstzrange(%s,%s,'[)'),%s FROM accepted WHERE %s""",
            (k, [r[0] for r in fresh], start, end, k, change.action != "remove"),
        )


def source_fact(tx, submission, position, valid_at, known_at):
    """以已核来源身份查认知。只交出定位，不提供成员值或其他目标的选择。"""
    rows = tx.execute(
        """
        SELECT r.revision,k.submission_id,o.position,lower(p.valid),upper(p.valid),
               first_use.known_at,closed.known_at
        FROM ingestion.revision_occurrence seed
        JOIN ingestion.source_revision a ON a.id=seed.revision_id
        JOIN ingestion.source_revision r ON (r.source_id,r.generation,r.object_key)=
            (a.source_id,a.generation,a.object_key)
        JOIN ingestion.source_period p ON p.revision_id=r.id
        JOIN ingestion.recognition k ON k.id=r.recognized
        JOIN ingestion.revision_occurrence o ON o.revision_id=r.id AND o.submission_id=k.submission_id
        JOIN ingestion.recognition first_use ON first_use.id=p.known_from
        LEFT JOIN ingestion.recognition closed ON closed.id=p.known_until
        WHERE seed.submission_id=%s AND seed.position=%s AND p.valid @> %s::timestamptz
          AND first_use.known_at<=coalesce(%s,statement_timestamp())
          AND (closed.id IS NULL OR closed.known_at>coalesce(%s,statement_timestamp()))
        """,
        (submission, position, valid_at, known_at, known_at),
    ).fetchall()
    if not rows:
        return None
    if len(rows) > 1:
        raise IntakeError("revision_dispute")
    revision, ref, pos, start, end, known, closed = rows[0]
    return {
        "revision": str(revision),
        "submission": ref,
        "position": pos,
        "validFrom": start,
        "validUntil": end,
        "knownFrom": known,
        "knownUntil": closed,
    }


def source_facts(tx, occurrences, start, end, *, at_point=False, known_at=None):
    """只按已裁定的送达位置解析有独立身份的源修订。更正后仍可定位旧事实，不追随新修订。"""
    return {
        (ref, pos): (revision, source, covered and not disputed)
        for ref, pos, revision, source, covered, disputed, _, _ in _source_rows(
            tx, occurrences, start, end, at_point, known_at
        )
    }


def member_codes(tx, occurrences, known_at):
    """确定版内按来源、代次和对象键归并。局部编号不携带原键，也不声明当前有效。"""
    codes = {}
    return {
        (ref, pos): codes.setdefault((source, generation, key), len(codes))
        for ref, pos, _, source, _, disputed, generation, key in _source_rows(
            tx, occurrences, None, None, False, known_at
        )
        if not disputed
    }


def _source_rows(tx, occurrences, start, end, at_point, known_at):
    if not occurrences:
        return ()
    submissions, positions = zip(*occurrences, strict=True)
    return tx.execute(
        """
        SELECT o.submission_id,o.position,r.id,r.source_id,
          EXISTS(SELECT FROM ingestion.source_period p
             JOIN ingestion.recognition opened ON opened.id=p.known_from
             LEFT JOIN ingestion.recognition closed ON closed.id=p.known_until
             WHERE p.revision_id=r.id AND opened.known_at<=t.cutoff
               AND (closed.known_at IS NULL OR t.cutoff<closed.known_at)
               AND CASE WHEN %s THEN p.valid @> %s::timestamptz
                        ELSE p.valid @> tstzrange(%s,%s,'[)') END),
          EXISTS(SELECT FROM ingestion.revision_occurrence other
             JOIN ingestion.submission s ON s.id=other.submission_id
             WHERE other.revision_id=r.id AND other.claim_digest<>o.claim_digest
               AND s.received_at<=t.cutoff),r.generation,r.object_key
        FROM unnest(%s::uuid[],%s::bigint[]) input(submission_id,position)
        JOIN ingestion.revision_occurrence o USING(submission_id,position)
        JOIN ingestion.source_revision r ON r.id=o.revision_id
        JOIN ingestion.recognition k ON k.id=r.recognized AND k.submission_id=o.submission_id
        CROSS JOIN (SELECT coalesce(%s,transaction_timestamp()) AS cutoff) t
        WHERE k.known_at<=t.cutoff
        """,
        (at_point, start, start, end, list(submissions), list(positions), known_at),
    ).fetchall()


def outstanding(item, disputes):
    """对账只报告已知材料差额，尚未对目标作采用决定。"""
    change = item.change
    pending = {}
    if change.action == "replace" and (
        not change.complete
        or item.batch.coverage != "complete"
        or not change.valid_from
    ):
        pending["incomplete_replacement"] = ()
    if change.action in ("patch", "remove"):
        missing = tuple(
            i
            for i, ref in enumerate(change.references)
            if (isinstance(ref, SourceRef) and ref.previous_revision is None)
            or (not isinstance(ref, SourceRef) and not change.base_content)
        )
        if missing:
            pending["missing_predecessor"] = missing
    conflict = tuple(i for i in range(item.batch.received) if (item.id, i) in disputes)
    if conflict:
        pending["revision_conflict"] = conflict
    return pending


def check_seed(items, parts, disputes, models):
    seen = set()
    selected = Counter()
    for part in parts:
        item = items[part.submission]
        if not item.change:
            continue
        selected[item.id] += len(part.positions)
        for pos in part.positions:
            if not 0 <= pos < item.batch.received:
                raise IntakeError("selection_not_admitted")
            if (item.id, pos) in disputes:
                raise IntakeError("revision_dispute")
            if item.change.references:
                reference = item.change.references[pos]
                if reference.previous_revision is not None:
                    raise IntakeError("selection_not_admitted")
                key = (
                    item.binding.source,
                    item.change.generation,
                    reference.source_key,
                )
                if key in seen:
                    raise IntakeError("identity_conflict")
                seen.add(key)
    for ref, count in selected.items():
        item = items[ref]
        if models[item.binding.contract].changes.atomic and (
            item.batch.coverage != "complete" or count != item.batch.received
        ):
            raise IntakeError("selection_not_admitted")


@dataclass(frozen=True)
class Prior:
    submission: UUID
    position: int
    value: dict


@dataclass(frozen=True)
class Difference:
    effect: str
    incoming: int | None
    prior: int | None
    reason: str
    fields: tuple[tuple[str, ...], ...] = ()
    # 仅局部修改需交出合并后的新成员，保持和整行替换均引用原位置。
    merged: dict | None = None


def assess_correction(
    model, item, material, before, items, disputes, base, allow_partial
):
    """以确定切面为前态。prior 是版内逻辑位置，incoming 是本次送达位置。"""
    declaration = item.change
    action = declaration.action
    policy = model.changes
    old_keys = {}
    existing = {}
    eligible = set()
    for i, member in enumerate(before):
        old = items[member.submission]
        if member.submission == item.id:
            existing[member.position] = i
        if old.binding.source != item.binding.source:
            continue
        if old.change and old.change.generation != declaration.generation:
            continue
        eligible.add(i)
        if (
            old.change
            and old.change.references
            and isinstance(old.change.references[member.position], SourceRef)
        ):
            key = old.change.references[member.position].source_key
            old_keys.setdefault(key, []).append(i)
    problems = outstanding(item, disputes)
    blocked = {i: reason for reason, indices in problems.items() for i in indices}
    for issue in (*item.batch.conflicts, *item.batch.unknown):
        blocked.setdefault(issue.member, issue.reason)
    refs = declaration.references
    repeated = Counter(
        r.source_key if isinstance(r, SourceRef) else r.position for r in refs
    )

    def assess(i):
        ref = refs[i] if refs else None
        if i in blocked:
            return Difference("pending", i, None, blocked[i])
        if i in existing:
            return Difference("pending", i, existing[i], "existing_occurrence")
        if (
            ref
            and repeated[ref.source_key if isinstance(ref, SourceRef) else ref.position]
            > 1
        ):
            return Difference("pending", i, None, "ambiguous_input")
        pos = previous = None
        if isinstance(ref, Occurrence):
            pos = ref.position
            if pos not in eligible:
                return Difference("pending", i, None, "unknown_occurrence")
        elif isinstance(ref, SourceRef):
            matches = old_keys.get(ref.source_key, ())
            if len(matches) > 1:
                return Difference("pending", i, None, "ambiguous_predecessor")
            if matches:
                pos = matches[0]
                member = before[pos]
                previous = (
                    items[member.submission].change.references[member.position].revision
                )
                if action == "append":
                    return Difference("pending", i, pos, "existing_source_key")
                if (
                    ref.previous_revision is not None
                    and ref.previous_revision != previous
                ):
                    return Difference("pending", i, pos, "predecessor_conflict")
                if ref.revision < previous or (
                    ref.revision == previous and action != "replace"
                ):
                    return Difference("pending", i, pos, "stale_revision")
            elif ref.previous_revision is not None:
                return Difference("pending", i, None, "missing_predecessor")
        if (
            pos is not None
            and (before[pos].submission, before[pos].position) in disputes
        ):
            return Difference("pending", i, pos, "disputed_predecessor")
        if (
            action == "replace"
            and isinstance(ref, SourceRef)
            and pos is not None
            and ref.revision == previous
        ):
            return Difference("retain", i, pos, "same_revision")
        if action in ("append", "replace"):
            return Difference("add" if pos is None else "modify", i, pos, action)
        if pos is None:
            return Difference("pending", i, None, "missing_predecessor")
        if action == "remove":
            return Difference("exit", i, pos, "remove")
        try:
            merged, fields = apply_patch(
                model.descriptor, before[pos].value, material[i]
            )
        except (TypeError, ValueError) as exc:
            return Difference("pending", i, pos, str(exc))
        return Difference("modify", i, pos, "patch", fields, merged)

    changes = [assess(i) for i in range(item.batch.received)]
    reasons = []
    if declaration.base_content and declaration.base_content != base:
        reasons.append("base_conflict")
    if action == "replace":
        if "incomplete_replacement" in problems:
            reasons.append("incomplete_replacement")
        if any(
            (before[i].submission, before[i].position) in disputes for i in eligible
        ):
            reasons.append("disputed_predecessor")
        if policy.identity == "source_key" and any(
            not items[before[i].submission].change
            or not items[before[i].submission].change.references
            for i in eligible
        ):
            reasons.append("unknown_generation")
        present = {c.prior for c in changes}
        changes.extend(
            Difference("exit", None, i, "authoritative_absence")
            for i in sorted(eligible - present)
        )
    if model.descriptor.key:
        _check_keys(model.descriptor, before, material, changes)
    if (
        item.batch.coverage != "complete"
        and (policy.atomic or not allow_partial)
        and action != "replace"
    ):
        reasons.append("incomplete_group")
    if (policy.atomic or action == "replace") and any(
        c.effect == "pending" for c in changes
    ):
        reasons.append("group_unresolved")
    if reasons:
        changes = [
            Difference("pending", c.incoming, c.prior, reasons[0])
            if c.effect != "pending"
            else c
            for c in changes
        ]
    changed = {c.prior for c in changes if c.effect in ("exit", "modify", "retain")}
    changes.extend(
        Difference("retain", None, i, "unchanged")
        for i in range(len(before))
        if i not in changed
    )
    if model.descriptor.ordered and action != "replace":
        changes.sort(key=lambda d: d.prior if d.prior is not None else len(before))
    return tuple(changes), tuple(reasons)


def _check_keys(descriptor, before, material, changes):
    # 失败的修改恢复旧键，可能使依赖其腾位的另一项也失去资格。
    while True:
        active = [i for i, c in enumerate(changes) if c.effect in ("modify", "add")]
        removed = {c.prior for c in changes if c.effect in ("modify", "exit")}
        rows = [
            changes[i].merged
            if changes[i].merged is not None
            else material[changes[i].incoming]
            for i in active
        ]
        rows.extend(old.value for i, old in enumerate(before) if i not in removed)
        invalid = {
            active[issue.member]
            for issue in validate_shape(descriptor, rows).conflicts
            if issue.member < len(active)
        }
        if not invalid:
            return
        for i in invalid:
            changes[i] = replace(
                changes[i], effect="pending", reason="duplicate_key", merged=None
            )
