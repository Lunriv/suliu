"""M03 固定逻辑切面，在打开受控关系时才选择物理表示。"""

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, NamedTuple, Self
from uuid import UUID

from psycopg import sql
from psycopg.errors import InvalidTextRepresentation, UntranslatableCharacter
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import Field, model_validator

from .database import Session
from .model.descriptor import (
    DataDescriptor,
    Name,
    Path,
    Port,
    Record,
    Spec,
    Value,
    distinct_ports,
    leaf_paths,
)
from .model.registry import Domain, ResolvedModel
from .model.validation import Predicate


class ReadError(Exception):
    pass


@dataclass(frozen=True)
class ReadScope:
    """字段只按明确的叶路径读取。positions 为 None 时涵盖全部有效位置。"""

    fields: frozenset[Path]
    positions: frozenset[int] | None
    allow_partial: bool
    max_members: int
    internal: tuple[Predicate, ...] = ()
    predicate: Predicate | None = None
    decision_ref: UUID | None = None
    expressions: frozenset[Path] = frozenset()

    @property
    def conditions(self) -> tuple[Predicate, ...]:
        return (*self.internal, self.predicate) if self.predicate else self.internal

    def admitted_positions(
        self, coverage: str, valid: tuple[int, ...], upper: int
    ) -> tuple[int, ...]:
        if coverage != "complete" and not (self.allow_partial and valid):
            raise ReadError("incomplete_batch")
        positions = tuple(
            i for i in valid if self.positions is None or i in self.positions
        )
        if len(positions) > min(upper, self.max_members):
            raise ReadError("input_limit")
        return positions


@dataclass(frozen=True)
class SourceSlice:
    submission: UUID
    source: UUID
    binding_revision: int
    model: ResolvedModel
    positions: tuple[int, ...]
    coverage: str
    missing: int | None
    excess: int | None
    excluded: tuple[int, ...]
    scope: ReadScope
    group: int = 0
    contributors: tuple["SourcePart", ...] = ()

    @property
    def parts(self) -> tuple["SourceSlice", ...]:
        return (self,)

    @property
    def descriptor(self) -> DataDescriptor:
        return self.model.descriptor

    @property
    def predicate(self) -> Predicate | None:
        return self.scope.predicate


class TimeBasis(Spec):
    """确定目标选版的依据，与实际成员所在的内容版分开。"""

    selection: UUID
    content: UUID
    adopted_at: datetime
    valid_at: datetime | None
    known_at: datetime | None


@dataclass(frozen=True)
class Selection:
    dataset: UUID
    content: UUID
    scope: str
    adoption: UUID | None
    start: int
    count: int | None
    locals: tuple[int, ...] | None = None
    basis: TimeBasis | None = None

    def local(self, position):
        offset = position - self.start
        return self.locals[offset] if self.locals is not None else offset

    def parts(self, composition):
        if self.locals is None:
            yield from composition
            return
        if not self.locals:
            yield composition[0].select(())
            return
        wanted = set(self.locals)
        offset = 0
        for part in composition:
            indices = [i for i in range(len(part.positions)) if offset + i in wanted]
            if indices:
                yield part.select(indices)
            offset += len(part.positions)


def selected_contents(groups):
    return list(
        {g.content for g in groups} | {g.basis.content for g in groups if g.basis}
    )


@dataclass(frozen=True)
class CompositeSlice:
    """同构输入。缺口、条件和读取决定仍以各来源为准。"""

    parts: "tuple[SourceSlice | ComputedPart, ...]"
    model: ResolvedModel
    descriptor: DataDescriptor
    positions: range | tuple[int, ...]
    coverage: str
    predicate: Predicate | None
    content: UUID | None = None
    selections: tuple[Selection, ...] = ()
    decision_ref: UUID | None = None


@dataclass(frozen=True)
class ComputedPart:
    """计算生成的受管段。坐标在内容版内解释，不冒充接入提交。"""

    model: ResolvedModel
    positions: tuple[int, ...]
    coverage: str
    scope: ReadScope
    group: int
    submission = None
    contributors: tuple = ()
    values: list | None = None
    evaluation: dict | None = None

    @property
    def descriptor(self):
        return self.model.descriptor

    @property
    def predicate(self):
        return self.scope.predicate


@dataclass(frozen=True)
class ProducedSlice:
    """已验证的计算产物。位置由自身描述解释，不借用任一来源的模型和编号。"""

    descriptor: DataDescriptor
    positions: tuple[int, ...]
    scope: ReadScope
    representation: "Representation"

    @property
    def parts(self):
        return (self,)

    @property
    def predicate(self):
        return self.scope.predicate

    @property
    def decision_ref(self):
        return self.scope.decision_ref

    @property
    def coverage(self):
        return self.descriptor.coverage


type FixedSlice = SourceSlice | CompositeSlice | ProducedSlice


def compose_slice(
    parts: tuple[SourceSlice, ...],
    *,
    contract_revision: UUID | None = None,
    target: ResolvedModel | None = None,
    content: UUID | None = None,
    max_members: int,
    ordered: bool = False,
) -> CompositeSlice:
    """仅由用例传入已允许共同处理的契约和片段。段间次序需要单独依据。"""
    if not parts:
        raise ReadError("missing_input")
    model = target or parts[0].model
    if target is None:
        if (
            not contract_revision
            or model.contract_revision != contract_revision
            or any(part.model != model for part in parts)
        ):
            raise ReadError("incompatible_input")
    elif any(
        part.model.domain != target.domain
        or part.model.definition_id != target.definition_id
        for part in parts
    ):
        raise ReadError("incompatible_input")
    predicate = parts[0].predicate
    if any(part.predicate != predicate for part in parts):
        raise ReadError("incompatible_predicate")
    count = sum(len(part.positions) for part in parts)
    if count > max_members:
        raise ReadError("input_limit")
    if ordered and not model.descriptor.ordered:
        raise ReadError("order_unproven")
    levels = {part.coverage for part in parts}
    coverage = next(
        level for level in ("partial", "unknown", "complete") if level in levels
    )
    # 批内唯一不能证明跨段唯一。只有从已采用版恢复时才沿用整版验证过的键。
    descriptor = model.descriptor.model_copy(
        update={
            "key": model.descriptor.key if content else (),
            "ordered": ordered,
            "coverage": coverage,
        }
    )
    return CompositeSlice(
        parts, model, descriptor, range(count), coverage, predicate, content
    )


def segments(
    fixed: FixedSlice,
) -> Iterator[tuple[range | tuple[int, ...], SourceSlice]]:
    """直读沿用源位置，组合按获准范围分段。筛选、消重和限量不重新编号。"""
    start = 0
    for part in fixed.parts:
        stop = start + len(part.positions)
        yield fixed.positions[start:stop], part
        start = stop


def subset(fixed: CompositeSlice, positions: set[int]) -> CompositeSlice:
    """按版内逻辑位置收窄，保留重排、重复出现和各段的访问条件。"""
    selected = []
    parts = []
    for logical, part in segments(fixed):
        indices = [j for j, i in enumerate(logical) if i in positions]
        if indices:
            selected.extend(logical[j] for j in indices)
            parts.append(
                replace(
                    part,
                    positions=tuple(part.positions[j] for j in indices),
                    contributors=tuple(
                        src.select(indices) for src in part.contributors
                    ),
                )
            )
    return replace(fixed, parts=tuple(parts), positions=tuple(selected))


def locate(fixed: FixedSlice, position: int) -> tuple[SourceSlice, int]:
    for logical, part in segments(fixed):
        if position in logical:
            return part, part.positions[logical.index(position)]
    raise ReadError("unknown_occurrence")


@dataclass(frozen=True)
class ReadResult:
    slice: FixedSlice
    fields: tuple[Path, ...]
    members: list[dict[str, Any]]
    truncated: bool
    positions: tuple[int, ...]
    # 仅记录发生消重的组，键为代表位置，组内包括代表自身。
    duplicates: dict[int, tuple[int, ...]]
    locations: tuple[dict[UUID, list[int]], ...] = ()
    payload_bytes: int = 0

    @property
    def direct_source(self) -> SourceSlice:
        if not isinstance(self.slice, SourceSlice):
            raise ReadError("not_direct_source")
        return self.slice

    @property
    def decision_ref(self) -> UUID | None:
        if isinstance(self.slice, SourceSlice):
            return self.slice.scope.decision_ref
        return self.slice.decision_ref


def reserve_originals(tx, decision, store, volumes):
    starts = []
    offset = 0
    for v in volumes:
        starts.append(offset)
        offset += v.members
    return [
        ref
        for (ref,) in tx.execute(
            """WITH made AS (INSERT INTO storage.original(prepared_by,endpoint,bucket,volume,first_member,members)
        SELECT %s,%s,%s,n-1,start_at,amount FROM unnest(%s::bigint[],%s::bigint[])
        WITH ORDINALITY parts(start_at,amount,n) RETURNING id,volume)
        SELECT id FROM made ORDER BY volume""",
            (
                decision,
                *store.binding,
                starts,
                [v.members for v in volumes],
            ),
        )
    ]


def bind_originals(tx, submission, refs, volumes, versions):
    tx.execute(
        """WITH parts AS (SELECT * FROM unnest(%s::uuid[],%s::bigint[],%s::text[],%s::text[])
              p(id,size,digest,version)),
        bound AS (INSERT INTO storage.representation
          (id,submission_id,layout,active,logical_positions,verified_at,payload_bytes,digest)
          SELECT id,%s,'json-file-v1',false,'{}',clock_timestamp(),size,decode(digest,'hex')
          FROM parts RETURNING id)
        UPDATE storage.original o SET version=p.version,representation_id=p.id
        FROM bound b JOIN parts p ON p.id=b.id WHERE o.id=p.id""",
        (
            refs,
            [len(v.data) for v in volumes],
            [v.digest for v in volumes],
            versions,
            submission,
        ),
    )


def original_receipts(tx, submission, identity, binding):
    return tuple(
        row[0]
        for row in tx.execute(
            """SELECT jsonb_build_object('number',o.volume,'representation',o.id,'mediaType','application/json',
           'size',r.payload_bytes,'sha256',encode(r.digest,'hex'),'start',o.first_member,'members',o.members,
           'available',(o.endpoint,o.bucket)=(%s,%s) AND o.removing_by IS NULL
               AND o.removed_by IS NULL AND o.isolated_by IS NULL)
        FROM storage.representation r JOIN storage.original o ON o.representation_id=r.id
        JOIN ingestion.submission s ON s.id=r.submission_id
        WHERE r.submission_id=%s AND s.acceptance->'identity'=%s ORDER BY o.volume""",
            (*binding, submission, Jsonb(identity)),
        )
    )


def discard_candidates(db, store, refs):
    # 提交结果未知时，先等正在绑定的事务结束，再判定哪些键仍可清理。
    with db.transaction() as tx:
        pending = [
            ref
            for (ref,) in tx.execute(
                """SELECT id FROM storage.original
                   WHERE id=ANY(%s) AND (endpoint,bucket)=(%s,%s)
                     AND representation_id IS NULL FOR UPDATE""",
                (refs, *store.binding),
            )
        ]
    for ref in pending:
        store.discard(ref)
    if pending:
        with db.transaction() as tx:
            tx.execute(
                """DELETE FROM storage.original
                   WHERE id=ANY(%s) AND (endpoint,bucket)=(%s,%s)
                     AND representation_id IS NULL""",
                (pending, *store.binding),
            )


def store_submission(tx: Session, submission: UUID, members: list[Any]) -> None:
    representation = tx.execute(
        """
        INSERT INTO storage.representation (submission_id,layout,active)
        VALUES (%s,'jsonb-v1',true) RETURNING id
        """,
        (submission,),
    ).fetchone()[0]
    _write_members(tx, representation, members)


def _write_members(tx, representation, members):
    try:
        tx.execute(
            """
            INSERT INTO storage.member (representation_id,position,payload)
            SELECT %s, ordinal-1, payload
            FROM jsonb_array_elements(%s) WITH ORDINALITY AS m(payload,ordinal)
            """,
            (representation, Jsonb(members)),
        )
    except (UntranslatableCharacter, InvalidTextRepresentation) as exc:
        # JSONB 无法表示零字符及孤立的代理码位，不能替换原字符。
        raise RepresentationError("unsupported_json_value") from exc


class RepresentationError(Exception):
    pass


type Location = tuple[UUID, int]


@dataclass(frozen=True)
class Representation:
    id: UUID
    # 物理顺序与目标顺序不一致时才需要映射。共享段固定到最终载体。
    remap: dict[int, int] | None = None
    shared: dict[int, Location] = field(default_factory=dict)

    def at(self, position: int) -> Location:
        if position in self.shared:
            return self.shared[position]
        if self.remap is not None:
            if position not in self.remap:
                raise ReadError("representation_incomplete")
            position = self.remap[position]
        return self.id, position


def requires_copy(
    parts: tuple[SourceSlice, ...],
    terms: dict[UUID, datetime | None],
    retain_until: datetime | None,
    independent: bool,
) -> list[tuple[UUID, tuple[int, ...]]]:
    """07.1 现有提交表示只能按原授权引用。无固定期限时依赖每次实际重读资格。"""
    return [
        (part.submission, part.positions)
        for part in parts
        if independent
        or retain_until
        and (not terms[part.submission] or terms[part.submission] < retain_until)
    ]


def carrier_expiries(tx, refs):
    return dict(
        tx.execute(
            """SELECT id,valid_until FROM storage.representation
           WHERE id=ANY(%s::uuid[]) AND (content_id IS NOT NULL OR result_id IS NOT NULL)""",
            (list(refs),),
        ).fetchall()
    )


def covers_copy(tx, content, positions, until):
    _, managed = _layouts(tx, (), (content,))
    layout = managed.get(content)
    if not layout:
        return False
    # 共享片段必须同时满足目标表示与实际载体的期限，提交原件仍只算引用。
    carriers = {layout.id, *(layout.at(pos)[0] for pos in positions)}
    terms = carrier_expiries(tx, carriers)
    return carriers == terms.keys() and all(
        term and (not until or term >= until) for term in terms.values()
    )


def share_representation(tx, fixed, content, decision):
    # 已合并值不能回退到补丁原件。只复用最终载体及原期限，不再串接一层引用。
    row = tx.execute(
        """SELECT valid_until FROM storage.representation
        WHERE content_id=%s AND active""",
        (fixed.content,),
    ).fetchone()
    if row:
        shared = dict(
            enumerate(loc for group in physical_locations(tx, fixed) for loc in group)
        )
        candidate = prepare_representation(
            tx,
            content=content,
            members={},
            shared=shared,
            decision=decision,
            until=row[0],
        )
        activate_representation(tx, candidate)


def _layouts(tx, submissions, contents):
    # 失效的表示与没有独立表示要分开：后者可以按组成读取，前者不能悄悄退回未修订的原件。
    rows = tx.execute(
        """
        SELECT r.submission_id,r.content_id,r.id,r.logical_positions,
               r.layout='jsonb-v1' AND (r.valid_until IS NULL OR r.valid_until>statement_timestamp()),
               (SELECT jsonb_agg(jsonb_build_array(p.logical_start,p.member_count,p.carrier_id,p.physical_start))
                FROM storage.part p JOIN LATERAL (SELECT id,layout,valid_until FROM storage.representation WHERE id=p.carrier_id FOR SHARE) c ON true
                WHERE p.representation_id=r.id AND c.layout='jsonb-v1'
                  AND (c.valid_until IS NULL OR c.valid_until>statement_timestamp()))
        FROM storage.representation r
        WHERE r.active AND (r.submission_id=ANY(%s::uuid[]) OR r.content_id=ANY(%s::uuid[])) FOR SHARE OF r
    """,
        (list(submissions), list(contents)),
    ).fetchall()
    sources = {}
    managed = {}
    for source, content, ref, order, valid, runs in rows:
        targets, key = (sources, source) if source else (managed, content)
        if not valid:
            targets[key] = None
            continue
        remap = None if order is None else {p: i for i, p in enumerate(order)}
        shared = {}
        for start, count, carrier, offset in runs or ():
            carrier = UUID(carrier)
            shared.update((start + i, (carrier, offset + i)) for i in range(count))
        targets[key] = Representation(ref, remap, shared)
    return sources, managed


def choose_representations(
    tx: Session, submissions: set[UUID]
) -> dict[UUID, Representation]:
    sources, _ = _layouts(tx, submissions, ())
    if any(not sources.get(s) for s in submissions):
        raise ReadError("representation_unavailable")
    return sources


def resolve_locations(tx, segments, groups=(), content=None) -> list[list[Location]]:
    """每段输入为分区序号、提交、源位置、切面位置。先还原版内位置，再定位物理行。"""
    submissions = {s for _, s, _, _ in segments if s}
    contents = (
        {g.content for g in groups} if groups else ({content} if content else set())
    )
    if contents:
        sources, managed = _layouts(tx, submissions, contents)
    else:
        sources, managed = choose_representations(tx, submissions), {}
    result = []
    for index, source, positions, logical in segments:
        version = groups[index].content if groups else content
        if version in managed:
            layout = managed[version]
            indices = (groups[index].local(p) for p in logical) if groups else logical
        else:
            layout = sources.get(source)
            indices = positions
        if not layout:
            raise ReadError("representation_unavailable")
        result.append([layout.at(p) for p in indices])
    return result


def physical_locations(tx: Session, fixed: FixedSlice):
    if isinstance(fixed, ProducedSlice):
        return [[fixed.representation.at(pos) for pos in fixed.positions]]
    composite = isinstance(fixed, CompositeSlice)
    indexed = list(segments(fixed))
    transient = {
        i
        for i, (_, p) in enumerate(indexed)
        if isinstance(p, ComputedPart) and p.values is not None
    }
    if len(transient) == len(indexed):
        return [[] for _ in indexed]
    resolved = resolve_locations(
        tx,
        [
            (part.group, part.submission, part.positions, logical)
            for i, (logical, part) in enumerate(indexed)
            if i not in transient
        ],
        fixed.selections if composite else (),
        fixed.content if composite else None,
    )
    for i in sorted(transient):
        resolved.insert(i, [])
    return resolved


@dataclass(frozen=True)
class Prepared:
    id: UUID
    content: UUID | None
    submission: UUID | None
    count: int
    payload_bytes: int
    digest: bytes
    result: UUID | None = None


def _runs(shared: dict[int, Location]):
    """只压缩逻辑与物理位置同时连续的片段。"""
    runs = []
    for logical, (carrier, physical) in sorted(shared.items()):
        if runs:
            start, ref, offset, count = runs[-1]
            if (
                logical == start + count
                and ref == carrier
                and physical == offset + count
            ):
                runs[-1] = (start, ref, offset, count + 1)
                continue
        runs.append((logical, carrier, physical, 1))
    return runs


def prepare_representation(
    tx: Session,
    *,
    content: UUID | None = None,
    submission: UUID | None = None,
    result: UUID | None = None,
    members: dict[int, Any],
    shared: dict[int, Location],
    decision: UUID,
    until: datetime | None,
    order: tuple[int, ...] | None = None,
) -> Prepared:
    """同一事务内准备并核验。members 只含本版另存的完整值，键与 shared 都是目标局部位置。"""
    if result is not None:
        count = tx.execute(
            "SELECT member_count FROM computation.result WHERE ref=%s", (result,)
        ).fetchone()[0]
    elif content is not None:
        count = tx.execute(
            "SELECT member_count FROM storage.revision WHERE id=%s", (content,)
        ).fetchone()[0]
    else:
        count = tx.execute(
            "SELECT received FROM ingestion.submission WHERE id=%s", (submission,)
        ).fetchone()[0]
    positions = tuple(sorted(members)) if order is None else order
    if (
        len(positions) != len(members)
        or set(positions) != members.keys()
        or len(members) + len(shared) != count
        or members.keys() | shared.keys() != set(range(count))
    ):
        raise ReadError("representation_incomplete")
    mapping = None if positions == tuple(range(count)) else list(positions)
    ref = tx.execute(
        """INSERT INTO storage.representation
        (submission_id,content_id,result_id,layout,active,logical_positions,decision_id,valid_until)
        VALUES (%s,%s,%s,'jsonb-v1',false,%s,%s,%s) RETURNING id""",
        (submission, content, result, mapping, decision, until),
    ).fetchone()[0]
    if members:
        _write_members(tx, ref, [members[i] for i in positions])
    if shared:
        starts, carriers, offsets, lengths = zip(*_runs(shared), strict=True)
        tx.execute(
            """INSERT INTO storage.part
             SELECT %s,* FROM unnest(%s::bigint[],%s::uuid[],%s::bigint[],%s::bigint[])""",
            (ref, list(starts), list(carriers), list(offsets), list(lengths)),
        )
        # 引用必须直接落到确定物理行，其获准保留期还要覆盖本次承诺。
        size = tx.execute(
            """SELECT count(*) FROM storage.part p
             JOIN storage.representation c ON c.id=p.carrier_id
             JOIN storage.member m ON m.representation_id=c.id
                AND m.position>=p.physical_start AND m.position<p.physical_start+p.member_count AND m.isolated_by IS NULL
             WHERE p.representation_id=%s AND c.layout='jsonb-v1'
               AND (c.valid_until IS NULL OR c.valid_until>=%s)""",
            (ref, until),
        ).fetchone()[0]
        if size != len(shared):
            raise ReadError("representation_incomplete")
    # 按数据库中的映射还原，不用待写入列表直接充当核验结果。摘要仅描述本地 JSONB 载荷。
    actual, size, digest = tx.execute(
        """
        WITH loaded AS (
            SELECT CASE WHEN r.logical_positions IS NULL THEN m.position ELSE r.logical_positions[m.position+1] END AS logical,m.payload
            FROM storage.representation r JOIN storage.member m ON m.representation_id=r.id
            WHERE r.id=%s
        ), body AS (
            SELECT coalesce(jsonb_agg(jsonb_build_array(logical,payload) ORDER BY logical),'[]')::text AS data
            FROM loaded
        )
        SELECT data=%s::jsonb::text,(SELECT coalesce(sum(pg_column_size(payload)),0) FROM loaded),sha256(convert_to(data,'UTF8')) FROM body
    """,
        (ref, Jsonb([[i, members[i]] for i in sorted(members)])),
    ).fetchone()
    if not actual:
        raise ReadError("representation_incomplete")
    tx.execute(
        """UPDATE storage.representation SET verified_at=clock_timestamp(),payload_bytes=%s,digest=%s
                WHERE id=%s""",
        (size, digest, ref),
    )
    return Prepared(ref, content, submission, count, size, digest, result)


def activate_representation(tx: Session, prepared: Prepared):
    """仅切换当前读取位置。已经取得的物理引用仍指向原行。"""
    # 旧候选若已释放或其共享片段已退出，不能再进入可读集合。
    tx.execute(
        "SELECT id FROM storage.representation WHERE id=%s FOR UPDATE", (prepared.id,)
    )
    if tx.execute(
        """SELECT 1 FROM storage.disposal WHERE representation_id=%s
        UNION ALL SELECT 1 FROM storage.part p JOIN storage.disposal d ON d.representation_id=p.carrier_id
        WHERE p.representation_id=%s AND EXISTS (SELECT FROM unnest(d.positions) n
        WHERE n>=p.physical_start AND n<p.physical_start+p.member_count) LIMIT 1""",
        (prepared.id, prepared.id),
    ).fetchone():
        raise ReadError("representation_unavailable")
    tx.execute(
        """UPDATE storage.representation SET active=false
           WHERE active AND (submission_id=%s OR content_id=%s OR result_id=%s)""",
        (prepared.submission, prepared.content, prepared.result),
    )
    tx.execute(
        "UPDATE storage.representation SET active=true WHERE id=%s", (prepared.id,)
    )


def relocate_submission(tx: Session, submission: UUID, decision: UUID, *, order=None):
    """原件按实收位置迁移，包含未进入数据集的项。"""
    count = tx.execute(
        "SELECT received FROM ingestion.submission WHERE id=%s", (submission,)
    ).fetchone()[0]
    members = read_material(tx, submission, tuple(range(count)))
    return prepare_representation(
        tx,
        submission=submission,
        members=members,
        shared={},
        decision=decision,
        until=None,
        order=order,
    )


def prepare_copy(
    tx: Session,
    fixed: CompositeSlice,
    content: UUID,
    copy: set[int],
    decision: UUID,
    until: datetime,
    *,
    order=None,
):
    """沿已核切面读取需要独立保存的范围，其余位置固定到原有载体。"""
    selected = subset(fixed, copy) if copy else fixed
    read = open_read(
        tx, selected, tuple((name,) for name in fixed.descriptor.fields), len(copy)
    )
    if set(read.positions) != copy:
        raise ReadError("selection_not_admitted")
    members = dict(zip(read.positions, read.members, strict=True))
    shared = {}
    if len(copy) < len(fixed.positions):
        shared = {
            i: location
            for i, location in zip(
                fixed.positions,
                (row for group in physical_locations(tx, fixed) for row in group),
                strict=True,
            )
            if i not in copy
        }
    return prepare_representation(
        tx,
        content=content,
        members=members,
        shared=shared,
        decision=decision,
        until=until,
        order=order,
    )


def resolve_slice(
    *,
    submission: UUID,
    source: UUID,
    binding_revision: int,
    model: ResolvedModel,
    received: int,
    valid: tuple[int, ...],
    coverage: str,
    missing: int | None,
    excess: int | None,
    scope: ReadScope,
    max_members: int,
    selected: tuple[int, ...] | None = None,
) -> SourceSlice:
    positions = scope.admitted_positions(coverage, valid, max_members)
    if selected is not None:
        if not set(selected).issubset(positions):
            raise ReadError("selection_not_admitted")
        positions = selected
    excluded = tuple(sorted(set(range(received)).difference(valid)))
    return SourceSlice(
        submission,
        source,
        binding_revision,
        model,
        positions,
        coverage,
        missing,
        excess,
        excluded,
        scope,
    )


def read_material(tx: Session, submission: UUID, positions: tuple[int, ...]):
    """M02 取经选择的变化材料。补丁和移除声明没有完整记录的投影语义。"""
    layout = choose_representations(tx, {submission})[submission]
    physical = [layout.at(pos)[1] for pos in positions]
    rows = tx.execute(
        """SELECT m.payload FROM unnest(%s::bigint[]) WITH ORDINALITY AS p(pos,n)
        JOIN storage.member m ON m.representation_id=%s AND m.position=p.pos AND m.isolated_by IS NULL ORDER BY p.n""",
        (physical, layout.id),
    ).fetchall()
    if len(rows) != len(positions):
        raise ReadError("representation_incomplete")
    return {pos: row[0] for pos, row in zip(positions, rows, strict=True)}


def _projection(fixed: FixedSlice, paths: tuple[Path, ...], *, operands=False):
    tree = {}
    for path in paths:
        if not path:
            raise ReadError("unsupported_path")
        fields = fixed.descriptor.fields
        for i, name in enumerate(path):
            if name not in fields:
                raise ReadError("unknown_field")
            value = fields[name].value
            if i < len(path) - 1:
                if not isinstance(value, Record):
                    raise ReadError("unsupported_path")
                fields = value.fields
        leaves = tuple(leaf_paths(value, path))
        if any(
            not (
                part.scope.fields | part.scope.expressions
                if operands
                else part.scope.fields
            ).issuperset(leaves)
            for part in fixed.parts
        ):
            raise ReadError("field_restricted")
        branch = tree
        for name in path[:-1]:
            branch = branch.setdefault(name, {})
            if branch is None:
                break
        if branch is not None:
            branch[path[-1]] = None
    return tree


def _object_projection(tree, params, parent=()):
    """只送出请求的分支。SQL NULL 表示键不存在，JSON null 是显式值。"""
    pairs = []
    for key, children in tree.items():
        path = (*parent, key)
        name = f"branch{len(params)}"
        params[name] = list(path)
        ref = sql.Placeholder(name)
        value = sql.SQL("payload #> {}::text[]").format(ref)
        if children is not None:
            value = sql.SQL("""CASE WHEN {0} IS NULL THEN NULL WHEN {0}='null'::jsonb
                               THEN 'null'::jsonb ELSE {1} END""").format(
                value, _object_projection(children, params, path)
            )
        pairs.append(sql.SQL("(({}::text[])[{}],{})").format(ref, len(path), value))
    if not pairs:
        return sql.SQL("'{}'::jsonb")
    return sql.SQL("""(SELECT coalesce(jsonb_object_agg(k,v),'{{}}'::jsonb)
         FROM (VALUES {}) AS fields(k,v) WHERE v IS NOT NULL)""").format(
        sql.SQL(",").join(pairs)
    )


def comparable(column: sql.Composable, value: Value):
    """JSONB 仅为载体。对照 M01 的标量等价规则生成 PostgreSQL 比较值。"""
    text = sql.SQL("({} #>> '{{}}')").format(column)
    if value.type in ("integer", "decimal"):
        return sql.SQL("{}::numeric").format(text)
    if value.type == "instant":
        # M01 允许的显式偏移范围大于 PostgreSQL timestamptz 直接输入范围。
        return sql.SQL("""(CASE WHEN right({0},1)='Z' THEN left({0},-1)::timestamp
            ELSE left({0},-6)::timestamp - right({0},6)::interval END)""").format(text)
    if value.type in ("date", "boolean"):
        return sql.SQL("{}::" + value.type).format(text)
    return sql.SQL('({} COLLATE "C")').format(text)


def _where(model, conditions, params):
    tests = []
    signs = {"eq": "=", "gt": ">", "lt": "<", "ge": ">=", "le": "<="}
    for condition in conditions:
        i = len(params)
        key = f"p{i}"
        params[key] = list(condition.path)
        column = sql.SQL("(payload #> {}::text[])").format(sql.Placeholder(key))
        if condition.op == "missing":
            tests.append(sql.SQL("{} IS NULL").format(column))
        elif condition.op == "null":
            tests.append(sql.SQL("{} = 'null'::jsonb").format(column))
        else:
            value = model.field(condition.path).value
            parameter = condition.bind(model)
            if value.type == "instant":
                parameter = parameter.replace(tzinfo=None)
            params[f"v{i}"] = parameter
            tests.append(
                sql.SQL("{} {} {}").format(
                    comparable(column, value),
                    sql.SQL(signs[condition.op]),
                    sql.Placeholder(f"v{i}"),
                )
            )
    return sql.SQL(" AND ").join(tests) if tests else sql.SQL("TRUE")


@dataclass(frozen=True)
class ReadRelation:
    query: sql.Composed
    params: dict
    columns: dict[Path, sql.Identifier]
    locations: tuple[dict[UUID, list[int]], ...] = ()


def open_relation(
    tx: Session,
    fixed: FixedSlice,
    fields: tuple[Path, ...],
    expressions: tuple[Path, ...],
    *,
    test: Predicate | None = None,
    eligibility: Predicate | None = None,
) -> ReadRelation:
    """OpenRead 的数据库内分支。scan 只暴露申请的列，条件用列停留在输入层。"""
    _projection(fixed, fields + tuple(p.path for p in (test, eligibility) if p))
    if any(not part.scope.expressions.issuperset(expressions) for part in fixed.parts):
        raise ReadError("field_restricted")
    return _scan(tx, fixed, fields + expressions, test=test, eligibility=eligibility)


def _input(tx: Session, fixed: FixedSlice, params: dict):
    locations = physical_locations(tx, fixed)
    scans = []
    groups = fixed.selections if isinstance(fixed, CompositeSlice) else ()
    places = [{} for _ in groups] or [{}]
    for i, ((logical, part), rows) in enumerate(
        zip(segments(fixed), locations, strict=True)
    ):
        if isinstance(part, ComputedPart) and part.values is not None:
            # 虚拟值只在本次求值内存在。沿用相同谓词、投影及位置约定，不写入物理布局。
            params[f"payload{i}"] = Jsonb([part.values[pos] for pos in part.positions])
            params[f"original{i}"] = list(logical)
            scans.append(
                sql.SQL("""
                SELECT ({}::bigint[])[ordinal] AS position, payload, ({}) AS admitted
                FROM jsonb_array_elements({}::jsonb) WITH ORDINALITY AS slots(payload,ordinal)
            """).format(
                    sql.Placeholder(f"original{i}"),
                    _where(part.descriptor, part.scope.internal, params),
                    sql.Placeholder(f"payload{i}"),
                )
            )
            continue
        params[f"rows{i}"] = [pos for _, pos in rows]
        used = places[part.group] if groups else places[0]
        for carrier, pos in rows:
            used.setdefault(carrier, []).append(pos)
        # 同一来源段可同时指向独立修改行和继承载体。按数组成对读取，保持稀疏位置和重数。
        rep = sql.Placeholder(f"rep{i}")
        physical = sql.Placeholder(f"rows{i}")
        if rows and all(ref == rows[0][0] for ref, _ in rows):
            params[f"rep{i}"] = rows[0][0]
            slots = sql.SQL(
                "unnest({}::bigint[]) WITH ORDINALITY AS slots(physical,ordinal)"
            ).format(physical)
        else:
            params[f"rep{i}"] = [ref for ref, _ in rows]
            slots = sql.SQL(
                "unnest({}::uuid[],{}::bigint[]) WITH ORDINALITY AS slots(rep,physical,ordinal)"
            ).format(rep, physical)
            rep = sql.SQL("slots.rep")
        if isinstance(logical, range):
            position = sql.SQL("slots.ordinal - 1 + {}").format(logical.start)
        elif isinstance(fixed, SourceSlice) and list(logical) == params[f"rows{i}"]:
            position = sql.SQL("slots.physical")
        else:
            params[f"original{i}"] = list(logical)
            position = sql.SQL("({}::bigint[])[slots.ordinal]").format(
                sql.Placeholder(f"original{i}")
            )
        scans.append(
            sql.SQL("""
            SELECT {} AS position, m.payload, ({}) AS admitted
            FROM {}
            JOIN storage.member m ON m.representation_id={} AND m.position=slots.physical AND m.isolated_by IS NULL
        """).format(
                position,
                _where(part.descriptor, part.scope.internal, params),
                slots,
                rep,
            )
        )
    return sql.SQL(" UNION ALL ").join(scans), tuple(places)


def predicate_columns(descriptor, test, eligibility, params):
    return [
        sql.SQL("({}) AS {}").format(
            _where(descriptor, (condition,), params), sql.Identifier(name)
        )
        for name, condition in (("passed", test), ("eligible", eligibility))
        if condition
    ]


def _scan(tx, fixed, fields=(), *, tree=None, test=None, eligibility=None):
    params = {}
    inputs, places = _input(tx, fixed, params)
    predicate = fixed.predicate
    columns = {}
    selected = [sql.SQL("position")]
    selected.extend(predicate_columns(fixed.descriptor, test, eligibility, params))
    for i, path in enumerate(dict.fromkeys(fields)):
        name = f"f{i}"
        params[name] = list(path)
        columns[path] = sql.Identifier(name)
        selected.append(
            sql.SQL("payload #> {}::text[] AS {}").format(
                sql.Placeholder(name), columns[path]
            )
        )
    if tree is not None:
        selected.append(
            sql.SQL("{} AS payload").format(_object_projection(tree, params))
        )
    # 合版唯一性与逐项质量共用一次物理读取。让键分组只取键列，谓词留在聚合筛选之后。
    query = sql.SQL("""
        WITH input AS MATERIALIZED ({}), scan AS NOT MATERIALIZED (
          SELECT {} FROM input WHERE admitted AND {}
        )
    """).format(
        inputs,
        sql.SQL(",").join(selected),
        _where(fixed.descriptor, (predicate,) if predicate else (), params),
    )
    return ReadRelation(query, params, columns, places)


def read_rows(
    tx, relation, query, fixed, fields, limit, *, max_bytes=None
) -> ReadResult:
    # 输入必须在筛选之前对账。保留一项额外结果判定是否截断。
    statement = relation.query + sql.SQL("""
        SELECT counts.n, page.position, page.payload, page.duplicates
        FROM (SELECT count(*) AS n FROM input) counts
        LEFT JOIN ({} ORDER BY position LIMIT %(take)s) page ON TRUE
        ORDER BY page.position
    """).format(query)
    params = relation.params | {"take": limit + 1}
    if max_bytes is not None:
        # 超出计算输入上限时只传计数与字节数，不把已超限的投影载入应用内存。
        statement = relation.query + sql.SQL("""
            ,batch AS MATERIALIZED ({} ORDER BY position LIMIT %(take)s),
            measured AS (SELECT coalesce(sum(octet_length(payload::text)),0) AS bytes FROM batch)
            SELECT counts.n,page.position,page.payload,page.duplicates,measured.bytes
            FROM (SELECT count(*) AS n FROM input) counts CROSS JOIN measured
            LEFT JOIN batch page ON measured.bytes<=%(ceiling)s
            ORDER BY page.position
        """).format(query)
        params["ceiling"] = max_bytes
    rows = tx.execute(statement, params).fetchall()
    if rows[0][0] != len(fixed.positions):
        raise ReadError("representation_incomplete")
    size = rows[0][4] if max_bytes is not None else 0
    if max_bytes is not None and size > max_bytes:
        raise ReadError("calculation_byte_limit")
    page = rows[:limit] if rows[0][1] is not None else []
    return ReadResult(
        fixed,
        fields,
        [row[2] for row in page],
        rows[0][1] is not None and len(rows) > limit,
        tuple(row[1] for row in page),
        {row[1]: tuple(row[3]) for row in page if row[3]},
        relation.locations,
        size,
    )


def open_read(
    tx: Session,
    fixed: FixedSlice,
    fields: tuple[Path, ...],
    limit: int,
    *,
    operands=False,
    max_bytes=None,
) -> ReadResult:
    if limit < 0:
        raise ReadError("invalid_limit")
    tree = _projection(fixed, fields, operands=operands)
    relation = _scan(tx, fixed, tree=tree)
    return read_rows(
        tx,
        relation,
        sql.SQL("SELECT position,payload,NULL AS duplicates FROM scan"),
        fixed,
        fields,
        limit,
        max_bytes=max_bytes,
    )


@dataclass(frozen=True)
class Dataset:
    id: UUID
    model_revision: UUID
    partitions: tuple[str, ...]
    requirement: UUID
    rules: dict


@dataclass(frozen=True)
class SourcePart:
    role: str
    ordinal: int
    submission: UUID
    positions: tuple[int, ...]
    fields: frozenset[Path] | None = None
    others: tuple["SourcePart", ...] = ()
    coverage: str | None = None
    group: int = 0

    @property
    def sources(self):
        return (self, *self.others)

    def paths(self, paths):
        return tuple(p for p in paths if self.fields is None or p in self.fields)

    def select(self, indices):
        return replace(
            self,
            positions=tuple(self.positions[i] for i in indices),
            others=tuple(p.select(indices) for p in self.others),
        )


def source_scope(sources, paths, membership):
    """成员资格仅增加来源位置。空集占位段不能变成字段贡献。"""
    positions = tuple(i for s in sources for i in s.positions)
    if membership is not None and not positions:
        return membership, (), {p: frozenset() for p in paths}
    positions += membership or ()
    if all(s.fields is None for s in sources):
        return positions, tuple(paths), None
    fields = {
        p: frozenset(
            i for s in sources if s.fields is None or p in s.fields for i in s.positions
        )
        for p in paths
    }
    return positions, tuple(p for p in fields if fields[p]), fields


def register_dataset(
    tx: Session,
    domain: Domain,
    namespace: str,
    key: str,
    model: UUID,
    partitions: tuple[str, ...],
) -> UUID:
    row = tx.execute(
        """
        INSERT INTO storage.dataset(domain_id,namespace,stable_key,model_revision,partitions)
        SELECT id,%s,%s,%s,%s FROM model.domain WHERE organization=%s AND domain_key=%s
        ON CONFLICT DO NOTHING RETURNING id
    """,
        (namespace, key, model, list(partitions), domain.organization, domain.key),
    ).fetchone()
    if not row:
        raise ReadError("identity_conflict")
    return row[0]


def dataset(tx: Session, domain: Domain, ref: UUID, *, change=False) -> Dataset:
    if change:
        # 等待同一目标的写方后，用下一条语句取得最新要求。
        tx.execute(
            """SELECT s.id FROM storage.dataset s JOIN model.domain d ON d.id=s.domain_id
            WHERE s.id=%s AND d.organization=%s AND d.domain_key=%s FOR NO KEY UPDATE OF s""",
            (ref, domain.organization, domain.key),
        )
    row = tx.execute(
        """SELECT s.model_revision,s.partitions,r.id,r.rules FROM storage.dataset s
        JOIN model.domain d ON d.id=s.domain_id
        JOIN storage.requirement r ON r.dataset_id=s.id
        WHERE s.id=%s AND d.organization=%s AND d.domain_key=%s
        ORDER BY r.number DESC LIMIT 1""",
        (ref, domain.organization, domain.key),
    ).fetchone()
    if not row:
        raise ReadError("not_found")
    return Dataset(ref, row[0], tuple(row[1]), row[2], row[3])


def set_requirements(
    tx: Session, ref: UUID, rules: dict, decision: UUID, approval: UUID | None
) -> UUID:
    return tx.execute(
        """
        INSERT INTO storage.requirement(dataset_id,number,rules,decision_id,approval_id)
        SELECT %s,coalesce(max(number),0)+1,%s,%s,%s FROM storage.requirement WHERE dataset_id=%s
        RETURNING id""",
        (ref, Jsonb(rules), decision, approval, ref),
    ).fetchone()[0]


def content_target(
    tx: Session, domain: Domain, content: UUID, *, stop=False, adopted=False
):
    row = tx.execute(
        """SELECT r.dataset_id,r.model_revision,r.member_count,r.scope_key
        FROM storage.revision r JOIN storage.dataset s ON s.id=r.dataset_id
        JOIN model.domain d ON d.id=s.domain_id
        WHERE r.id=%s AND d.organization=%s AND d.domain_key=%s"""
        + (
            " AND EXISTS (SELECT FROM storage.adoption WHERE revision_id=r.id)"
            if adopted
            else ""
        )
        + (" FOR NO KEY UPDATE OF r" if stop else ""),
        (content, domain.organization, domain.key),
    ).fetchone()
    if not row:
        raise ReadError("not_found")
    return row


class Head(NamedTuple):
    selection: UUID
    content: UUID
    number: int
    at: datetime
    model: UUID


def heads(tx, ref, known_at=None, *, anchors=None):
    """每个分区只由实际选择确定当前模型。登记版仅用于尚无选择的范围。"""
    rows = tx.execute(
        """SELECT a.scope_key,a.id,a.revision_id,a.number,a.effective_at,r.model_revision
        FROM (SELECT DISTINCT ON (scope_key) * FROM storage.adoption
          WHERE dataset_id=%s AND (%s::timestamptz IS NULL OR effective_at<=%s)
            AND (%s::uuid[] IS NULL OR id=ANY(%s::uuid[]))
          ORDER BY scope_key,number DESC) a JOIN storage.revision r ON r.id=a.revision_id""",
        (ref, known_at, known_at, anchors, anchors),
    )
    return {
        scope: Head(selection, content, number, at, model)
        for scope, selection, content, number, at, model in rows
    }


def snapshot_heads(tx, selectors):
    """同一 SQL 语句固定多数据集、分区和获知口径的选择。模型与使用权仍独立解析。"""
    rows = tx.execute(
        """SELECT i.slot,h.scope_key,h.id,h.revision_id,h.number,h.effective_at,r.model_revision
        FROM jsonb_to_recordset(%s) AS i(slot integer,dataset uuid,known_at timestamptz)
        CROSS JOIN LATERAL (
            SELECT DISTINCT ON (scope_key) scope_key,id,revision_id,number,effective_at
            FROM storage.adoption
            WHERE dataset_id=i.dataset AND (i.known_at IS NULL OR effective_at<=i.known_at)
            ORDER BY scope_key,number DESC
        ) h JOIN storage.revision r ON r.id=h.revision_id""",
        (
            Jsonb(
                [
                    {
                        "slot": i,
                        "dataset": str(ref),
                        "known_at": at.isoformat() if at else None,
                    }
                    for i, (ref, at) in enumerate(selectors)
                ]
            ),
        ),
    )
    chosen = {selector: {} for selector in selectors}
    for index, scope, *head in rows:
        chosen[selectors[index]][scope] = Head(*head)
    return chosen


def current_selections(tx: Session, ref: UUID):
    return {scope: head[:3] for scope, head in heads(tx, ref).items()}


def current_models(tx, target):
    selected = heads(tx, target.id)
    return {
        selected[scope].model if scope in selected else target.model_revision
        for scope in target.partitions or ("",)
    }


def _positions(start, count, sparse):
    return tuple(sparse) if sparse is not None else tuple(range(start, start + count))


def _compositions(tx, refs):
    rows = tx.execute(
        """
        SELECT revision_id,role_key,ordinal,submission_id,source_start,member_count,source_positions,
               field_paths,supplement,(SELECT coverage FROM storage.revision WHERE id=revision_id)
        FROM storage.source_part WHERE revision_id=ANY(%s::uuid[])
        ORDER BY logical_start,member_count,supplement,role_key,ordinal""",
        (refs,),
    ).fetchall()
    result = {ref: [] for ref in refs}
    for ref, role, n, submission, start, count, sparse, fields, extra, coverage in rows:
        part = SourcePart(
            role,
            n,
            submission,
            _positions(start, count, sparse),
            frozenset(map(tuple, fields)) if fields is not None else None,
            coverage=coverage,
        )
        group = result[ref]
        if extra:
            group[-1] = replace(group[-1], others=(*group[-1].others, part))
        else:
            group.append(part)
    return result


def composition(tx: Session, revision: UUID) -> tuple[SourcePart, ...]:
    return tuple(_compositions(tx, [revision])[revision])


def membership_sources(tx, heads, valid_at=None):
    """退出依据只有来件位置，没有结果行或载荷字段。同一来件的适用位置按并集核权。"""
    rows = tx.execute(
        """SELECT submission_id,positions FROM unnest(%s::uuid[]) head
           CROSS JOIN LATERAL storage.membership_basis(head,%s)""",
        (list(heads), valid_at),
    )
    positions = {}
    for ref, used in rows:
        positions.setdefault(ref, set()).update(used)
    return {ref: tuple(sorted(used)) for ref, used in positions.items()}


def selected_parts(
    tx: Session, target: Dataset, scope: str, content: UUID | None = None
):
    """确定选择与显式指定版都先核父目标和范围。返回组成，不授予成员读取权。"""
    row = tx.execute(
        """SELECT a.revision_id FROM storage.adoption a
        JOIN storage.revision r ON r.id=a.revision_id
        WHERE a.dataset_id=%s AND a.scope_key=%s AND r.model_revision=%s
        AND (%s::uuid IS NULL OR a.revision_id=%s) ORDER BY a.number DESC LIMIT 1""",
        (target.id, scope, target.model_revision, content, content),
    ).fetchone()
    if not row:
        raise ReadError("content_conflict")
    return row[0], composition(tx, row[0])


def managed_origins(tx, domain, refs, kind):
    if kind == "content":
        origin = """SELECT r.id,r.dataset_id,r.model_revision FROM storage.revision r WHERE r.id=ANY(%s::uuid[])"""
    else:
        origin = """SELECT s.id,s.id AS dataset_id,CASE WHEN active.models=0 THEN s.model_revision ELSE active.model_revision END AS model_revision
          FROM storage.dataset s LEFT JOIN LATERAL (
            SELECT count(DISTINCT r.model_revision) AS models, CASE WHEN count(DISTINCT r.model_revision)=1 THEN (array_agg(r.model_revision))[1] END AS model_revision
            FROM (SELECT DISTINCT ON (scope_key) revision_id FROM storage.adoption
                  WHERE dataset_id=s.id ORDER BY scope_key,number DESC) a
            JOIN storage.revision r ON r.id=a.revision_id
          ) active ON true WHERE s.id=ANY(%s::uuid[])"""
    rows = tx.execute(
        """SELECT t.id,t.dataset_id,t.model_revision,m.definition_id FROM ("""
        + origin
        + """) t
        JOIN storage.dataset s ON s.id=t.dataset_id JOIN model.domain d ON d.id=s.domain_id
        LEFT JOIN model.revision m ON m.id=t.model_revision
        WHERE d.organization=%s AND d.domain_key=%s""",
        (refs, domain.organization, domain.key),
    ).fetchall()
    return {
        ref: ((dataset, definition, revision), None)
        for ref, dataset, revision, definition in rows
    }


def share_content(tx: Session, contents: list[UUID]):
    tx.execute(
        """SELECT 1 FROM storage.revision r JOIN storage.dataset d ON d.id=r.dataset_id
        WHERE r.id=ANY(%s::uuid[]) FOR SHARE OF d,r""",
        (contents,),
    )


def _version_paths(tx, heads, valid_at):
    """批量定位各分区选中分支的主段。只查修订与位置，不取载荷或重放补丁。"""
    paths = {head: [] for head in heads}
    refs = set()
    rows = tx.execute(
        """
        WITH RECURSIVE chain AS (
          SELECT id AS head,id,previous_id,correction_id,number,model_revision FROM storage.revision WHERE id=ANY(%s::uuid[])
          UNION ALL
          SELECT c.head,r.id,r.previous_id,r.correction_id,r.number,r.model_revision FROM chain c
          JOIN storage.revision r ON r.id=c.previous_id WHERE c.correction_id IS NOT NULL OR c.model_revision<>r.model_revision
        )
        SELECT c.head,c.id,c.correction_id,r.changes,
               (SELECT a.id FROM storage.adoption a WHERE a.revision_id=c.id ORDER BY a.number LIMIT 1),
               ARRAY(SELECT jsonb_build_array(p.submission_id,p.source_start,p.member_count,p.source_positions)
                     FROM storage.source_part p WHERE p.revision_id=c.id AND NOT p.supplement
                     ORDER BY p.logical_start)
        FROM chain c JOIN storage.revision r ON r.id=c.id ORDER BY c.number
        """,
        (list(paths),),
    )
    for head, version, incoming, changes, adoption, parts in rows:
        segments = [
            (UUID(ref), sparse if sparse is not None else range(start, start + count))
            for ref, start, count, sparse in parts
        ]
        refs.update(ref for ref, _ in segments)
        if incoming:
            refs.add(incoming)
        paths[head].append((version, incoming, changes, adoption, segments))
    headers = {
        ref: ((source, generation), action, identities, applies)
        for ref, source, generation, action, identities, applies in tx.execute(
            """SELECT id,source_id,change->>'generation',change->>'action',change->'references',
                  change->>'valid_from' IS NULL OR tstzrange((change->>'valid_from')::timestamptz,
                      (change->>'valid_until')::timestamptz,'[)') @> %s::timestamptz
                FROM ingestion.submission WHERE id=ANY(%s::uuid[])""",
            (valid_at, list(refs)),
        )
    }
    return paths, headers


def _effective_members(head, versions, headers, ordered):
    # 每次出现沿用源键或确定前态。前态始终按原版定位，不用有效时点裁剪后的序号。
    active = {}
    previous = []
    aliases = {}
    for version, incoming, changes, adoption, parts in versions:
        changed = {}
        applies = False
        if incoming:
            owner, action, _, applies = headers[incoming]
            if applies and action == "replace":
                active = {k: v for k, v in active.items() if k[:2] != owner}
        for d in changes or ():
            if d["effect"] == "pending":
                continue
            if d["effect"] == "exit":
                if applies:
                    active.pop(previous[d["prior"]], None)
            else:
                changed[d["incoming"]] = d["prior"]
        current = []
        repeats = {}
        for ref, positions in parts:
            origin, _, identities, effective = headers[ref]
            for pos in positions:
                occurrence = repeats.get((ref, pos), 0)
                repeats[ref, pos] = occurrence + 1
                address = (ref, pos, occurrence)
                key = identities[pos].get("source_key") if identities else None
                identity = (
                    (*origin, key)
                    if key is not None
                    else aliases.get(address, (*origin, *address))
                )
                if ref == incoming and pos in changed:
                    prior = changed[pos]
                    if prior is not None and key is None:
                        identity = previous[prior]
                        aliases[address] = identity
                include = effective and (
                    version == versions[0][0] or ref == incoming and pos in changed
                )
                if include or (identity in active and active[identity][0] == address):
                    active[identity] = (address, version, adoption, len(current))
                current.append(identity)
        previous = current
    result = [v[1:] for v in active.values()]
    return (
        result
        if ordered
        else sorted(result, key=lambda row: (row[0] != head, row[0], row[2]))
    )


def resolve_scopes(tx, target, scopes, valid_at, known_at, selected, ordered):
    # 迁移保持对应、次序及有效区间，只有源修订会改变时点成员。
    if valid_at:
        paths, headers = _version_paths(
            tx, [selected[scope].content for scope in scopes], valid_at
        )
    anchors = []
    for scope in scopes:
        selection, head, _, at, _ = selected[scope]
        basis = None
        if valid_at or known_at:
            basis = TimeBasis(
                selection=selection,
                content=head,
                adopted_at=at,
                valid_at=valid_at,
                known_at=known_at,
            )
        if valid_at is None:
            anchors.append((scope, head, selection, None, basis))
            continue
        occurrences = _effective_members(head, paths[head], headers, ordered)
        if not occurrences:
            # 空切面仍按该时点有效的来件解释，不能借用后来才生效的空快照。
            version, _, _, adoption, _ = next(
                (
                    step
                    for step in reversed(paths[head])
                    if step[1] and headers[step[1]][3]
                ),
                paths[head][0],
            )
            anchors.append(
                (scope, version, selection if version == head else adoption, [], basis)
            )
        for content, adoption, local in occurrences:
            if (
                not anchors
                or anchors[-1][:2] != (scope, content)
                or local <= anchors[-1][3][-1]
            ):
                anchors.append(
                    (
                        scope,
                        content,
                        selection if head == content else adoption,
                        [],
                        basis,
                    )
                )
            anchors[-1][3].append(local)
    parts = _compositions(tx, list({entry[1] for entry in anchors}))
    computed = [ref for ref, items in parts.items() if not items]
    counts = (
        dict(
            tx.execute(
                "SELECT id,member_count FROM storage.revision WHERE id=ANY(%s::uuid[])",
                (computed,),
            )
        )
        if computed
        else {}
    )
    groups = []
    offset = 0
    for scope, content, selection, local, basis in anchors:
        count = (
            (
                counts[content]
                if content in counts
                else sum(len(p.positions) for p in parts[content])
            )
            if local is None
            else len(local)
        )
        groups.append(
            Selection(
                target.id,
                content,
                scope,
                selection,
                offset,
                count,
                tuple(local) if local is not None else None,
                basis,
            )
        )
        offset += count or 0
    return tuple(groups), parts


def check_disjoint(
    tx: Session, active: dict, scope: str, parts: tuple[SourcePart, ...]
):
    """首轮按 (提交,源位置) 确认显式分区互斥。只核其他分区的当前版。"""
    others = [version for name, (_, version, _) in active.items() if name != scope]
    if not others:
        return
    occupied = {}
    for part in (s for p in parts for s in p.sources):
        occupied.setdefault(part.submission, set()).update(part.positions)
    rows = tx.execute(
        """SELECT submission_id,source_start,member_count,source_positions
        FROM storage.source_part WHERE revision_id=ANY(%s::uuid[]) AND submission_id=ANY(%s::uuid[])""",
        (others, list(occupied)),
    ).fetchall()
    for ref, start, count, sparse in rows:
        if not occupied[ref].isdisjoint(_positions(start, count, sparse)):
            raise ReadError("scope_conflict")


def destinations(tx: Session, submission: UUID, revisions: list[UUID] | None = None):
    """按源查所有真实去向。差额按指定版本集合的源位置并集计算。"""
    rows = tx.execute(
        """SELECT r.dataset_id,p.revision_id,p.role_key,p.ordinal,p.logical_start,
            p.source_start,p.member_count,p.source_positions
        FROM storage.source_part p JOIN storage.revision r ON r.id=p.revision_id
        WHERE submission_id=%s AND (%s::uuid[] IS NULL OR p.revision_id=ANY(%s::uuid[]))""",
        (submission, revisions, revisions),
    ).fetchall()
    for target, version, role, n, offset, start, count, sparse in rows:
        yield (
            target,
            version,
            role,
            n,
            range(offset, offset + count),
            _positions(start, count, sparse),
        )


def unselected(
    tx: Session, submission: UUID, received: int, revisions: list[UUID] | None = None
) -> tuple[int, ...]:
    """只扣除已取位置的并集。同一位置被多次采用仍只抵一次实收。"""
    taken = {
        position
        for *_, positions in destinations(tx, submission, revisions)
        for position in positions
    }
    return tuple(i for i in range(received) if i not in taken)


def record_version(
    tx,
    target,
    scope,
    previous,
    model,
    coverage,
    count,
    *,
    correction=None,
    changes=None,
    virtual=None,
):
    return tx.execute(
        """INSERT INTO storage.revision
        (dataset_id,scope_key,number,model_revision,previous_id,coverage,member_count,correction_id,changes,
         virtual_calculation,virtual_port,virtual_binding)
        SELECT %s,%s,coalesce(max(number),0)+1,%s,%s,%s,%s,%s,%s,%s,%s,%s FROM storage.revision WHERE dataset_id=%s
        RETURNING id""",
        (
            target.id,
            scope,
            model,
            previous,
            coverage,
            count,
            correction,
            Jsonb(changes) if changes is not None else None,
            virtual.revision if virtual else None,
            virtual.outputs[0].key if virtual else None,
            Jsonb(virtual.model_dump(mode="json")) if virtual else None,
            target.id,
        ),
    ).fetchone()[0]


def store_revision(
    tx: Session,
    target: Dataset,
    scope: str,
    previous: UUID | None,
    fixed: CompositeSlice,
    parts: tuple[SourcePart, ...],
    *,
    correction=None,
    changes=None,
) -> UUID:
    content = record_version(
        tx,
        target,
        scope,
        previous,
        fixed.model.revision,
        fixed.coverage,
        len(fixed.positions),
        correction=correction,
        changes=changes,
    )
    rows = []
    for (logical, _), head in zip(segments(fixed), parts, strict=True):
        for part in head.sources:
            positions = part.positions
            start = positions[0] if positions else 0
            continuous = all(p == start + i for i, p in enumerate(positions))
            rows.append(
                {
                    "role": part.role,
                    "ordinal": part.ordinal,
                    "submission": str(part.submission),
                    "offset_at": logical.start,
                    "fields": sorted(part.fields) if part.fields is not None else None,
                    "extra": part is not head,
                    "amount": len(logical),
                    "source_start": start if continuous else None,
                    "sparse": None if continuous else positions,
                }
            )
    tx.execute(
        """INSERT INTO storage.source_part
        (revision_id,role_key,ordinal,submission_id,logical_start,member_count,source_start,source_positions,field_paths,supplement)
        SELECT %s,role,ordinal,submission,offset_at,amount,source_start,sparse,fields,extra
        FROM jsonb_to_recordset(%s) AS x(role text,ordinal int,submission uuid,
            offset_at bigint,amount bigint,source_start bigint,sparse bigint[],fields jsonb,extra boolean)""",
        (content, Jsonb(rows)),
    )
    return content


def select_revision(
    tx: Session,
    target: Dataset,
    scope: str,
    previous: UUID | None,
    number: int,
    content: UUID,
    decision: UUID,
    judgment: UUID | None,
) -> tuple[UUID, datetime]:
    return tx.execute(
        """INSERT INTO storage.adoption
        (dataset_id,scope_key,number,revision_id,previous_id,requirement_id,decision_id,judgment_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id,effective_at""",
        (
            target.id,
            scope,
            number,
            content,
            previous,
            target.requirement,
            decision,
            judgment,
        ),
    ).fetchone()


class AssetMember(Port):
    dataset: UUID


class Composition(Spec):
    responsible: Name
    maintenance_basis: Name
    members: tuple[AssetMember, ...] = Field(min_length=2)

    @model_validator(mode="after")
    def validate_members(self) -> Self:
        distinct_ports(self.members)
        return self


def asset(tx, domain, ref, *, change=False, bind=False):
    row = tx.execute(
        """SELECT a.stopped_by FROM storage.asset a JOIN model.domain d ON a.domain_id=d.id
        WHERE a.id=%s AND d.organization=%s AND d.domain_key=%s"""
        + (" FOR NO KEY UPDATE OF a" if change else " FOR SHARE OF a" if bind else ""),
        (ref, domain.organization, domain.key),
    ).fetchone()
    if not row:
        raise ReadError("not_found")
    if (change or bind) and row[0]:
        raise ReadError("target_stopped")


def composition_version(tx, ref, version):
    """按已定位的资产和局部版号还原，保持原项序和重复出现。"""
    rows = tx.execute(
        """SELECT v.responsible,v.maintenance_basis,m.port,m.role_key,m.ordinal,m.dataset_id
        FROM storage.asset_version v JOIN storage.asset_member m ON (m.asset_id,m.version)=(v.asset_id,v.number)
        WHERE v.asset_id=%s AND v.number=%s ORDER BY m.item""",
        (ref, version),
    ).fetchall()
    if not rows:
        raise ReadError("version_conflict")
    return Composition(
        responsible=rows[0][0],
        maintenance_basis=rows[0][1],
        members=tuple(
            AssetMember(port=p, role=r, ordinal=i, dataset=d)
            for _, _, p, r, i, d in rows
        ),
    )


def register_asset(tx, domain, key):
    row = tx.execute(
        """INSERT INTO storage.asset(domain_id,asset_key)
        SELECT id,%s FROM model.domain WHERE organization=%s AND domain_key=%s
        ON CONFLICT DO NOTHING RETURNING id""",
        (key, domain.organization, domain.key),
    ).fetchone()
    if not row:
        raise ReadError("identity_conflict")
    return row[0]


def change_asset(tx, domain, ref, expected, value, decision, stop_basis=None):
    if expected:
        asset(tx, domain, ref, change=True)
        current = tx.execute(
            "SELECT max(number) FROM storage.asset_version WHERE asset_id=%s", (ref,)
        ).fetchone()[0]
        if current != expected:
            raise ReadError("version_conflict")
        if stop_basis:
            tx.execute(
                "UPDATE storage.asset SET stopped_by=%s,stop_basis=%s WHERE id=%s",
                (decision, stop_basis, ref),
            )
            return current
        if composition_version(tx, ref, current) == value:
            raise ReadError("unchanged_version")
    number = expected + 1
    tx.execute(
        """INSERT INTO storage.asset_version(asset_id,number,responsible,maintenance_basis,decision_id)
        VALUES (%s,%s,%s,%s,%s)""",
        (ref, number, value.responsible, value.maintenance_basis, decision),
    )
    tx.execute(
        """INSERT INTO storage.asset_member(asset_id,version,item,port,role_key,ordinal,dataset_id)
        SELECT %s,%s,n-1,m.port,m.role,m.ordinal,m.dataset
        FROM jsonb_array_elements(%s) WITH ORDINALITY AS a(entry,n)
        CROSS JOIN LATERAL jsonb_to_record(entry) AS m(port text,role text,ordinal bigint,dataset uuid)""",
        (ref, number, Jsonb(value.model_dump(mode="json")["members"])),
    )
    return number


def check_models(tx, pairs):
    """逐项核对端口要求的确定模型，登记与历史版本均可定位，不隐式采用最新版。"""
    datasets, models = zip(*pairs, strict=True)
    missing = tx.execute(
        """SELECT FROM unnest(%s::uuid[],%s::uuid[]) p(dataset,model)
        WHERE NOT EXISTS (SELECT FROM storage.dataset WHERE id=p.dataset AND model_revision=p.model)
          AND NOT EXISTS (SELECT FROM storage.revision WHERE dataset_id=p.dataset AND model_revision=p.model)
        LIMIT 1""",
        (list(datasets), list(models)),
    ).fetchone()
    if missing is not None:
        raise ReadError("incompatible_input")


def verify_pin(tx, content, representation, until):
    """只允许固定已核验的本版表示。默认重读可使用等价布局，不绑定当时的物理位置。"""
    row = tx.execute(
        """SELECT valid_until FROM storage.representation
        WHERE id=%s AND content_id=%s AND active AND layout='jsonb-v1'
        AND verified_at IS NOT NULL AND valid_until>statement_timestamp() FOR SHARE""",
        (representation, content),
    ).fetchone()
    if not row or until and row[0] < until:
        raise ReadError("representation_unavailable")


# 只用位置对应关系，绝不按摘要合并不同权属的载体。
_COPIES = """
WITH source_scope AS (
    SELECT id FROM ingestion.submission WHERE id=%(submission)s OR
      (source_id=%(source)s AND (%(binding)s::bigint IS NULL OR binding_revision=%(binding)s))
), affected AS (
    SELECT l.carrier,l.physical,true AS owned FROM storage.local_position l
    JOIN source_scope s ON s.id=l.submission_id
    WHERE %(position)s::bigint IS NULL OR l.logical=%(position)s
    UNION ALL
    SELECT r.id,l.physical,true
    FROM storage.representation r LEFT JOIN storage.local_position l ON l.carrier=r.id
    WHERE r.result_id=%(result)s AND (%(position)s::bigint IS NULL OR l.logical=%(position)s)
    UNION ALL
    SELECT o.id,0,(%(position)s::bigint IS NULL OR o.members=1)
    FROM storage.original o JOIN storage.representation r ON r.id=o.representation_id
    JOIN source_scope s ON s.id=r.submission_id
    WHERE %(position)s::bigint IS NULL OR (%(position)s>=o.first_member AND %(position)s<o.first_member+o.members)
    UNION ALL
    SELECT c.carrier,c.physical,o.field_paths IS NULL FROM storage.origin_position o
    JOIN source_scope s ON s.id=o.submission_id
    JOIN storage.content_location c ON c.content_id=o.revision_id AND c.logical=o.logical
    WHERE (%(position)s::bigint IS NULL OR o.source_position=%(position)s)
      AND (%(path)s::text[] IS NULL OR o.field_paths IS NULL OR EXISTS (
        SELECT FROM jsonb_array_elements(o.field_paths) f
        WHERE (ARRAY(SELECT jsonb_array_elements_text(f)))[:cardinality(%(path)s::text[])]=%(path)s::text[]))
    UNION ALL
    SELECT c.carrier,c.physical,c.representation_id=c.carrier FROM storage.content_location c
    JOIN storage.revision v ON v.id=c.content_id
    WHERE (v.id=%(content)s OR v.dataset_id=%(dataset)s) AND (%(position)s::bigint IS NULL OR c.logical=%(position)s)
    UNION ALL
    -- 全借用的表示本身只有映射。正常退出可解除映射，不能把借入行算成自有行。
    SELECT r.id,NULL,true FROM storage.representation r JOIN storage.revision v ON v.id=r.content_id
    WHERE %(order)s::uuid IS NULL AND %(position)s::bigint IS NULL
      AND (v.id=%(content)s OR v.dataset_id=%(dataset)s) AND cardinality(r.logical_positions)=0
    UNION ALL
    SELECT r.id,CASE WHEN r.layout='json-file-v1' THEN 0 ELSE l.physical END,true FROM storage.representation r LEFT JOIN storage.local_position l ON l.carrier=r.id
    WHERE r.id=%(normal)s
), hits AS (
    SELECT carrier,coalesce(array_agg(DISTINCT physical ORDER BY physical) FILTER (WHERE physical IS NOT NULL),'{}') AS positions,
        bool_and(coalesce(owned,false)) AS owned
    FROM affected WHERE (%(only)s::uuid IS NULL OR carrier=%(only)s) GROUP BY carrier
), page AS (
    SELECT r.id,r.submission_id,r.content_id,r.result_id,r.active,r.valid_until,r.layout,h.positions,h.owned,
           r.payload_bytes,encode(r.digest,'hex') AS digest,
           count(*) OVER() AS total
    FROM hits h JOIN storage.representation r ON r.id=h.carrier
    LEFT JOIN ingestion.submission s ON s.id=r.submission_id LEFT JOIN ingestion.source src ON src.id=s.source_id
    LEFT JOIN storage.revision v ON v.id=r.content_id LEFT JOIN storage.dataset x ON x.id=v.dataset_id
    LEFT JOIN computation.result e ON e.ref=r.result_id
    JOIN model.domain d ON d.id=coalesce(src.domain_id,x.domain_id,e.domain_id)
    WHERE d.organization=%(org)s AND d.domain_key=%(domain)s
), selected AS (
    SELECT * FROM page WHERE (%(after)s::uuid IS NULL OR id>%(after)s) ORDER BY id LIMIT %(limit)s
), links AS (
    SELECT DISTINCT p.id,c.content_id,c.representation_id,c.physical,c.logical
    FROM selected p JOIN storage.content_location c ON c.carrier=p.id AND c.physical=ANY(p.positions)
    WHERE NOT EXISTS (SELECT FROM storage.disposal z WHERE z.representation_id=c.representation_id AND z.action='release')
), refs AS (
    SELECT DISTINCT l.id,l.content_id,l.representation_id,coalesce(r.active,true) AS selected
    FROM links l LEFT JOIN storage.representation r ON r.id=l.representation_id
    UNION SELECT id,content_id,id,active FROM selected WHERE content_id IS NOT NULL AND cardinality(positions)=0
)
SELECT p.*,statement_timestamp() AS cutoff,o.volume,o.first_member,o.members,o.endpoint,o.bucket,o.version,o.removing_by,
    removal.restriction_id AS removing_order,removal.details->>'object_route' AS removing_route,
    CASE WHEN o.version IS NOT NULL AND o.removed_by IS NULL THEN ARRAY[0]::bigint[] ELSE
    ARRAY(SELECT m.position FROM storage.member m WHERE m.representation_id=p.id AND m.position=ANY(p.positions) ORDER BY m.position) END AS present,
    CASE WHEN o.isolated_by IS NOT NULL AND o.removed_by IS NULL THEN ARRAY[0]::bigint[] ELSE
    ARRAY(SELECT m.position FROM storage.member m WHERE m.representation_id=p.id AND m.position=ANY(p.positions)
          AND m.isolated_by IS NOT NULL ORDER BY m.position) END AS isolated,
    ARRAY(SELECT DISTINCT content_id FROM refs WHERE id=p.id ORDER BY content_id) AS contents,
    ARRAY(SELECT DISTINCT content_id FROM refs WHERE id=p.id AND selected) AS live,
    ARRAY(SELECT DISTINCT representation_id FROM refs WHERE id=p.id AND representation_id<>p.id ORDER BY representation_id) AS shared,
    ARRAY(SELECT DISTINCT a.id FROM refs f JOIN storage.adoption a ON a.revision_id=f.content_id
          WHERE f.id=p.id AND f.selected AND NOT EXISTS (SELECT FROM storage.adoption n WHERE n.previous_id=a.id)) AS adoptions,
    (SELECT max((q.rules->>'retain_until')::timestamptz) FROM refs f JOIN storage.adoption a ON a.revision_id=f.content_id
        JOIN storage.requirement q ON q.id=a.requirement_id WHERE f.id=p.id AND f.selected) AS retention,
    (SELECT jsonb_agg(jsonb_build_object('receipt',z.decision_id,'action',z.action,'performedAt',z.performed_at,
             'positions',z.positions,'withdrawalRef',a.restriction_id,'verification',d.decision_id) ORDER BY z.performed_at)
        FROM storage.disposal z JOIN governance.audit a ON a.id=z.decision_id
        LEFT JOIN LATERAL (SELECT decision_id FROM governance.disposition WHERE disposal_id=z.decision_id
           AND restriction_id=%(order)s ORDER BY observed_at DESC LIMIT 1) d ON true
        WHERE z.representation_id=p.id AND (z.positions && p.positions OR z.action='release')) AS receipts
FROM selected p LEFT JOIN storage.original o ON o.representation_id=p.id
LEFT JOIN governance.audit removal ON removal.id=o.removing_by ORDER BY p.id
"""


def locate_copies(
    tx, domain, target, scope, *, order=None, after=None, limit=1, only=None
):
    params = {
        "source": None,
        "submission": None,
        "binding": None,
        "dataset": None,
        "content": None,
        "result": None,
        "normal": None,
        "org": domain.organization,
        "domain": domain.key,
        "only": only,
        "order": order,
        "position": scope.position,
        "path": list(scope.path) if scope.path else None,
        "after": after,
        "limit": limit,
    }
    if target is None:
        params["normal"] = only
    else:
        params[target.kind] = target.ref
        params["binding"] = target.binding
    cursor = tx.execute(_COPIES, params)
    cursor.row_factory = dict_row
    return cursor.fetchall()


def begin_removal(tx, ref, decision, *, previous, isolated):
    # 核对原件期间没有占用数据库连接。只有原处置范围仍成立才能进入待核。
    pending = tx.execute(
        """UPDATE storage.original SET removing_by=%s WHERE id=%s
           AND removing_by IS NOT DISTINCT FROM %s AND removed_by IS NULL
           AND (isolated_by IS NOT NULL)=%s""",
        (decision, ref, previous, isolated),
    )
    if not pending.rowcount:
        raise ReadError("representation_unavailable")


def dispose_representation(tx, ref, positions, action, decision, *, original=False):
    """记录本库处置或已核实的指定对象版本移除，外部持有和备份另计。"""
    at = tx.execute(
        """INSERT INTO storage.disposal(decision_id,representation_id,action,positions)
        VALUES (%s,%s,%s,%s) RETURNING performed_at""",
        (decision, ref, action, positions),
    ).fetchone()[0]
    if original:
        changed = tx.execute(
            """UPDATE storage.original SET isolated_by=%s WHERE id=%s
               AND isolated_by IS NULL AND removing_by IS NULL AND removed_by IS NULL"""
            if action == "isolate"
            else "UPDATE storage.original SET removed_by=%s,removing_by=NULL WHERE id=%s AND removed_by IS NULL",
            (decision, ref),
        )
    elif action == "isolate":
        changed = tx.execute(
            """UPDATE storage.member SET isolated_by=%s WHERE representation_id=%s
            AND position=ANY(%s::bigint[]) AND isolated_by IS NULL""",
            (decision, ref, positions),
        )
    else:
        changed = tx.execute(
            """DELETE FROM storage.member WHERE representation_id=%s AND position=ANY(%s::bigint[])""",
            (ref, positions),
        )
    if changed.rowcount != len(positions):
        raise ReadError("representation_incomplete")
    return at


def disposal_evidence(tx, order, receipt):
    row = tx.execute(
        """SELECT a.domain_key,z.action,z.performed_at FROM storage.disposal z
        JOIN governance.audit a ON a.id=z.decision_id
        WHERE z.decision_id=%s AND a.restriction_id=%s AND z.action IN ('isolate','erase')
        AND CASE WHEN EXISTS (SELECT FROM storage.original o WHERE o.representation_id=z.representation_id)
        THEN EXISTS (SELECT FROM storage.original o WHERE o.representation_id=z.representation_id AND
            CASE WHEN z.action='erase' THEN o.removed_by=z.decision_id ELSE o.isolated_by=z.decision_id END)
        ELSE NOT EXISTS (SELECT FROM unnest(z.positions) p
            LEFT JOIN storage.member m ON m.representation_id=z.representation_id AND m.position=p
            WHERE CASE WHEN z.action='erase' THEN m.position IS NOT NULL ELSE m.isolated_by IS DISTINCT FROM z.decision_id END) END""",
        (receipt, order),
    ).fetchone()
    return {"holder": row[0], "action": row[1], "at": row[2]} if row else None
