"""M04 只在已经核准的有界投影上检索。编号是该投影内的顺序，不是原表行号。"""

import math
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Literal, Self
from uuid import UUID

from psycopg import DataError, sql
from pydantic import Field, StrictFloat, StrictInt, model_validator

from ..database import Session
from ..model.descriptor import Array, DataDescriptor, Name, Path, Spec
from .plan import CalculationError

LEXICAL_VERSION = "postgres-simple-v2"
SUBSTRING_VERSION = "postgres-substring-v1"
SPLIT_VERSION = "unicode-scalar-v1"
SEMANTIC_VERSION = "pgvector-exact-f32-v1"
RRF_SMOOTHING = 60


class Chunking(Spec):
    size: StrictInt = Field(gt=0)
    overlap: StrictInt = Field(default=0, ge=0)

    @model_validator(mode="after")
    def advances(self) -> Self:
        if self.overlap >= self.size:
            raise ValueError("overlap_must_be_smaller_than_size")
        return self


class Image(Spec):
    kind: Literal["image"]
    asset: Path
    left: Path
    top: Path
    right: Path
    bottom: Path


class Clip(Spec):
    kind: Literal["video", "audio"]
    asset: Path
    start_ms: Path
    end_ms: Path


type Media = Annotated[Image | Clip, Field(discriminator="kind")]


class Space(Spec):
    """空间标识写入源模型的声明列。相同维数或相同编码器名称不能替代空间。"""

    key: Name
    model: Name
    version: Name
    content_encoder: Name
    query_encoder: Name
    preprocessing: Name
    compatibility_basis: Name
    dimensions: StrictInt = Field(ge=1, le=16000)
    metric: Literal["cosine", "inner_product", "l2"]
    normalization: Literal["none", "unit"]
    data_type: Literal["float32"] = "float32"
    vector_path: Path
    space_path: Path

    @property
    def fields(self):
        return {"embedding": self.vector_path, "space": self.space_path}

    def check(self, descriptor: DataDescriptor):
        vector = descriptor.fields["embedding"].value
        label = descriptor.fields["space"].value
        if not (
            isinstance(vector, Array)
            and vector.items.type in ("decimal", "integer")
            and label.type in ("text", "enum")
            and (label.type != "enum" or self.key in label.values)
        ):
            raise CalculationError("incompatible_space")


type Component = (
    StrictInt | StrictFloat | Annotated[str, Field(pattern=r"^-?[0-9]+(\.[0-9]+)?$")]
)


class VectorQuery(Spec):
    space: UUID
    values: tuple[Component, ...] = Field(min_length=1, max_length=16000)


class ChangedRange(Spec):
    record: StrictInt = Field(ge=0)
    start: StrictInt = Field(ge=0)
    end: StrictInt = Field(ge=0)
    replacement_length: StrictInt = Field(ge=0)

    @model_validator(mode="after")
    def interval(self) -> Self:
        if self.end < self.start:
            raise ValueError("invalid_interval")
        return self


class ChangedClip(ChangedRange):
    kind: Literal["video", "audio"]


class ChangedBox(Spec):
    kind: Literal["image"]
    record: StrictInt = Field(ge=0)
    box: tuple[StrictInt, StrictInt, StrictInt, StrictInt]

    @model_validator(mode="after")
    def rectangle(self) -> Self:
        x0, y0, x1, y1 = self.box
        if not (0 <= x0 < x1 and 0 <= y0 < y1):
            raise ValueError("invalid_media_location")
        return self


type Change = ChangedRange | ChangedClip | ChangedBox


class Search(Spec):
    text: Path | None = None
    query: Name | None = None
    match: Literal["terms", "phrase", "substring"] = "terms"
    vector: VectorQuery | None = None
    chunks: Chunking | None = None
    media: Media | None = None
    change: Change | None = None
    limit: StrictInt = Field(default=10, gt=0)
    expected_build: UUID | None = None

    @model_validator(mode="after")
    def possible(self) -> Self:
        if self.query is None and self.vector is None:
            raise ValueError("query_required")
        if self.query is not None and (not self.query.strip() or not self.text):
            raise ValueError("text_required")
        if self.chunks is not None and self.vector is not None:
            # 全行向量不能冒充某个切分段的向量。
            raise ValueError("chunk_vectors_required")
        if isinstance(self.change, (ChangedClip, ChangedBox)):
            if not self.media or self.media.kind != self.change.kind:
                raise ValueError("invalid_media_location")
        elif self.change and not self.text:
            raise ValueError("text_required")
        if self.query is None and "match" in self.model_fields_set:
            raise ValueError("lexical_query_required")
        return self

    @property
    def method(self):
        if self.query is None:
            return "vector"
        return "hybrid" if self.vector else "full_text"

    @property
    def lexical_version(self):
        if not self.query:
            return None
        return SUBSTRING_VERSION if self.match == "substring" else LEXICAL_VERSION

    def fields(self, space: Space | None):
        paths = {"text": self.text} if self.text else {}
        if space:
            paths.update(space.fields)
        if self.media:
            for key in type(self.media).model_fields:
                if key != "kind":
                    paths[key] = getattr(self.media, key)
        return paths


@dataclass(frozen=True)
class Unit:
    record: int
    start: int
    text: str | None
    embedding: str | None
    media: dict | None

    @property
    def end(self):
        return self.start + len(self.text or "")

    def location(self):
        result = {"record": self.record}
        if self.text is not None:
            result.update(start=self.start, end=self.end, unit="unicode_scalar")
        if self.media:
            result.update(media=self.media)
        return result


def _regions(row, media) -> dict | None:
    if not media:
        return None
    missing = any(row.get(k) is None for k in type(media).model_fields if k != "kind")
    if missing or not row.get("asset"):
        raise CalculationError("media_location_required")
    ref = {"kind": media.kind, "asset": row["asset"]}
    if isinstance(media, Image):
        x0, y0, x1, y1 = (int(row[k]) for k in ("left", "top", "right", "bottom"))
        if not (0 <= x0 < x1 and 0 <= y0 < y1):
            raise CalculationError("invalid_media_location")
        return ref | {"unit": "pixel", "box": [x0, y0, x1, y1]}
    start, end = int(row["start_ms"]), int(row["end_ms"])
    if not 0 <= start < end:
        raise CalculationError("invalid_media_location")
    return ref | {"unit": "millisecond", "start": start, "end": end}


def _embedding(values, space: Space, *, query=False) -> str | None:
    if len(values) != space.dimensions or any(v is None for v in values):
        raise CalculationError("invalid_vector")
    # pgvector 的 vector 以 float32 比较，检查也要使用同一精度。
    try:
        vec = [struct.unpack("f", struct.pack("f", float(v)))[0] for v in values]
        norm = math.sqrt(math.fsum(x * x for x in vec))
    except (OverflowError, ValueError):
        raise CalculationError("invalid_vector") from None
    if not math.isfinite(norm):
        raise CalculationError("invalid_vector")
    if norm == 0 and space.metric == "cosine":
        if query:
            raise CalculationError("zero_query_vector")
        return None
    if space.normalization == "unit" and not math.isclose(norm, 1, rel_tol=1e-5):
        raise CalculationError("unnormalized_vector")
    return "[" + ",".join(map(str, vec)) + "]"


def _fragments(text, chunks):
    if not chunks or not text:
        yield 0, text
        return
    for offset in range(0, len(text), chunks.size - chunks.overlap):
        yield offset, text[offset : offset + chunks.size]
        if offset + chunks.size >= len(text):
            return


def units_for(
    search: Search, space: Space | None, result, max_units: int, max_bytes: int
):
    descriptor = result.descriptor
    if space:
        space.check(descriptor)
    if search.text and descriptor.fields["text"].value.type != "text":
        raise CalculationError("text_required")
    if search.media:
        for key in type(search.media).model_fields:
            if key == "kind":
                continue
            expected = "text" if key == "asset" else "integer"
            if descriptor.fields[key].value.type != expected:
                raise CalculationError("invalid_media_location")
    units = []
    byte_count = 0
    counts = {"rows": len(result.read.members), "withText": 0, "withVector": 0}
    for ordinal, row in enumerate(result.read.members):
        text = row.get("text")
        vector = None
        if space and row.get("embedding") is not None:
            if row.get("space") != space.key:
                raise CalculationError("incompatible_space")
            vector = _embedding(row["embedding"], space)
        counts["withText"] += int(bool(text))
        counts["withVector"] += int(vector is not None)
        if not text and vector is None:
            continue
        media = _regions(row, search.media)
        for start, fragment in _fragments(text, search.chunks):
            byte_count += len((fragment or "").encode())
            if len(units) >= max_units or byte_count > max_bytes:
                raise CalculationError("retrieval_limit")
            units.append(Unit(ordinal, start, fragment, vector, media))
    counts["units"] = len(units)
    return units, counts


def _intersects(media, change):
    if isinstance(change, ChangedBox):
        left, top, right, bottom = change.box
        x0, y0, x1, y1 = media["box"]
        return left < x1 and x0 < right and top < y1 and y0 < bottom
    if change.end - change.start != change.replacement_length:
        return change.start < media["end"]
    return (
        change.start < change.end
        and change.start < media["end"]
        and media["start"] < change.end
    )


def affected(units: list[Unit], change: Change, members) -> list[int]:
    """等长替换只碰相交单元。长度变化还会改变后续单元的定位。"""
    if change.record >= len(members):
        raise CalculationError("invalid_interval")
    if isinstance(change, (ChangedClip, ChangedBox)):
        # 只在获准构建内按声明的原件版标识找相邻段。不能靠另给对象名探测隐藏范围。
        origin = next((u.media for u in units if u.record == change.record), None)
        if origin is None:
            raise CalculationError("invalid_interval")
        return [
            i
            for i, unit in enumerate(units)
            if unit.media["asset"] == origin["asset"]
            and _intersects(unit.media, change)
        ]
    text = members[change.record].get("text")
    if text is None or change.end > len(text):
        raise CalculationError("invalid_interval")
    shifted = change.end - change.start != change.replacement_length
    return [
        i
        for i, unit in enumerate(units)
        if unit.record == change.record
        and (
            shifted
            and (change.start < unit.end or change.start == unit.end == len(text))
            or not shifted
            and change.start < change.end
            and change.start < unit.end
            and unit.start < change.end
        )
    ]


def vector_extension(tx):
    extension = tx.execute(
        """SELECT n.nspname, e.extversion FROM pg_extension e
           JOIN pg_namespace n ON n.oid=e.extnamespace WHERE e.extname='vector'"""
    ).fetchone()
    if not extension:
        raise CalculationError("vector_unavailable")
    return extension


def _lexical(tx: Session, units: list[Unit], search: Search):
    query = search.query
    fragments = [u.text or "" for u in units]
    if search.match == "substring":
        return tx.execute(
            """SELECT i-1,(length(fragment)-length(replace(fragment,%(query)s,'')))::bigint
                         /length(%(query)s) AS score
            FROM unnest(%(fragments)s::text[]) WITH ORDINALITY items(fragment,i)
            WHERE strpos(fragment,%(query)s)>0 ORDER BY score DESC,i""",
            {"query": query, "fragments": fragments},
        ).fetchall()
    # PostgreSQL 对超长词项、过大位置会静默丢弃。长段须先切分或改用显式子串。
    if any(len(text.encode()) > 2046 for text in (*fragments, query)):
        raise CalculationError("shorter_fragments_required")
    parser = "phraseto_tsquery" if search.match == "phrase" else "plainto_tsquery"
    # tsvector 每个词只保存前 255 个位置。只对达到上限的片段核对原词数，
    # 以免误把第 256 次出现才命中的短语判为空，或用截断的词频排名。
    stmt = sql.SQL("""
        WITH corpus AS MATERIALIZED (
            SELECT i-1 AS unit,fragment,to_tsvector('pg_catalog.simple',fragment) AS doc
            FROM unnest(%s::text[]) WITH ORDINALITY items(fragment,i)
        ), saturated AS MATERIALIZED (
            SELECT fragment FROM corpus
            WHERE EXISTS (SELECT FROM unnest(doc) p WHERE cardinality(p.positions)=255)
        ), terms AS (SELECT {}('pg_catalog.simple',%s) AS q)
        SELECT unit,ts_rank_cd(doc,q) AS score FROM corpus,terms
        WHERE doc @@ q
        UNION ALL
        SELECT NULL,NULL WHERE EXISTS (
            SELECT FROM saturated WHERE EXISTS (
                SELECT FROM ts_debug('pg_catalog.simple',fragment) d,
                     unnest(d.lexemes) l(lexeme)
                GROUP BY l.lexeme HAVING count(*)>255
            )
        )
        ORDER BY score DESC NULLS FIRST,unit
    """).format(sql.Identifier("pg_catalog", parser))
    rows = tx.execute(stmt, (fragments, query)).fetchall()
    if rows and rows[0][0] is None:
        raise CalculationError("shorter_fragments_required")
    return rows


def _semantic(tx: Session, units: list[Unit], search: Search, space: Space, schema):
    query = _embedding(search.vector.values, space, query=True)
    operator = {"l2": "<->", "cosine": "<=>", "inner_product": "<#>"}[space.metric]
    # 按距离升序。内积运算符输出负内积，余弦距离对外转换成相似度。
    expression = sql.SQL("v OPERATOR({}.{}) %s::{}.vector").format(
        sql.Identifier(schema), sql.SQL(operator), sql.Identifier(schema)
    )
    statement = sql.SQL("""
        WITH corpus AS MATERIALIZED (
            SELECT i-1 AS unit, raw::{}.vector AS v
            FROM unnest(%s::text[]) WITH ORDINALITY items(raw,i) WHERE raw IS NOT NULL
        )
        SELECT unit,{} AS distance FROM corpus ORDER BY distance, unit
    """).format(sql.Identifier(schema), expression)
    try:
        rows = tx.execute(statement, ([u.embedding for u in units], query)).fetchall()
    except DataError:
        raise CalculationError("invalid_vector") from None
    if any(not math.isfinite(value) for _, value in rows):
        raise CalculationError("invalid_vector")
    if space.metric == "cosine":
        return [(i, 1.0 - v) for i, v in rows]
    if space.metric == "inner_product":
        return [(i, -v) for i, v in rows]
    return rows


@dataclass(frozen=True)
class Rank:
    unit: int
    score: float
    text_rank: int | None
    vector_rank: int | None


def rank(tx, units, search: Search, space: Space | None, extension=None):
    lexical = _lexical(tx, units, search) if search.query else []
    semantic = _semantic(tx, units, search, space, extension[0]) if space else []
    if search.method == "full_text":
        return [
            Rank(unit, value, i, None) for i, (unit, value) in enumerate(lexical, 1)
        ]
    if search.method == "vector":
        return [
            Rank(unit, value, None, i) for i, (unit, value) in enumerate(semantic, 1)
        ]
    text = {unit: i for i, (unit, _) in enumerate(lexical, 1)}
    vector = {unit: i for i, (unit, _) in enumerate(semantic, 1)}
    fused = [
        Rank(
            unit,
            sum(1 / (RRF_SMOOTHING + r[unit]) for r in (text, vector) if unit in r),
            text.get(unit),
            vector.get(unit),
        )
        for unit in text.keys() | vector.keys()
    ]
    return sorted(fused, key=lambda item: (-item.score, item.unit))


def compare_at_k(reference: Sequence, proposed: Sequence, k: int) -> dict:
    """在同一可见集合和相同版本上与外部候选方法做对照。少返不缩小分母。"""
    if k <= 0:
        raise ValueError("positive_k_required")
    expected, actual = list(reference[:k]), list(proposed[:k])
    hits = len(set(expected) & set(actual))
    return {
        "expected": len(expected),
        "returned": len(actual),
        "hits": hits,
        "recallAtK": hits / len(expected) if expected else None,
        "sameOrder": expected == actual,
    }
