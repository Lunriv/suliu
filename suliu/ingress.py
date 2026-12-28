"""部署侧 discover 列出对象，observe 提交结构。原有来源命令按绑定版提交一批成员。"""

import argparse
import csv
import io
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterable, Mapping
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from .client import Client, SuliuError
from .model.changes import Change
from .model.descriptor import Instant, Name, Scalar, integer_value
from .model.observations import NativeKind, ObservedField, SchemaObservation
from .model.segments import PositionName, Segment
from .model.validation import scalar_value


class IngressError(ValueError):
    """本地拒绝原因，不包含原值、连接信息或驱动错误。"""


class _Column(BaseModel, extra="forbid"):
    path: list[Name] = Field(default_factory=list, min_length=1)
    type: NativeKind | None = None
    null: Name | None = None
    missing: Name | None = None


_COLUMNS = TypeAdapter(dict[Name, _Column])
_POSITION = TypeAdapter(PositionName)
_DATE = Scalar(type="date")
_INSTANT = Instant(type="instant", precision=6)


def _columns(mapping):
    try:
        columns = _COLUMNS.validate_python(mapping, strict=True)
    except ValidationError:
        raise IngressError("映射必须按源列名声明路径、类型或标记") from None
    if not columns:
        raise IngressError("映射不能为空")
    for name, col in columns.items():
        if not col.path:
            col.path = [name]
        if col.null is not None and col.null == col.missing:
            raise IngressError("空值与缺席标记必须不同")
    paths = sorted(col.path for col in columns.values())
    if any(a == b[: len(a)] for a, b in pairwise(paths)):
        raise IngressError("目标字段路径重叠")
    return columns


def _object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise IngressError("JSON 对象内字段重名")
    return value


def _reject_number(_):
    raise IngressError("JSON 精确小数须用十进制字符串，不接受浮点数和非有限数")


def _json(text):
    try:
        return json.loads(
            text,
            object_pairs_hook=_object,
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
    except IngressError:
        raise
    except (ValueError, RecursionError):
        raise IngressError("JSON 格式无效或嵌套过深") from None


def _read(path, limit):
    if path is None:
        raw = sys.stdin.buffer.read(limit + 1)
    else:
        with Path(path).open("rb") as stream:
            raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise IngressError("源文件或映射文件超出单批字节上限")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise IngressError("文件必须是 UTF-8 编码") from None


def _names(names):
    if not names or any(not isinstance(k, str) or not k or "\0" in k for k in names):
        raise IngressError("需要非空列名")
    if len(set(names)) != len(names):
        raise IngressError("列名重复")


def _file_rows(kind, path, limit, columns):
    text = _read(None if path == "-" else path, limit)
    if kind == "json":
        values = _json(text)
        if not isinstance(values, list):
            raise IngressError("JSON 顶层必须是成员数组")
        yield from values
    elif kind == "jsonl":
        for number, line in enumerate(io.StringIO(text), 1):
            try:
                yield _json(line)
            except IngressError as error:
                raise IngressError(f"第 {number} 行，{error}") from None
    else:
        # csv.reader 的 strict 仍会接受未加引号的字段中途出现双引号。
        field = re.compile(r'(?:"(?:[^"]++|"")*"|[^",\r\n]*)(?:,|\r\n?|\n|\Z)')
        offset = 0
        while offset < len(text):
            match = field.match(text, offset)
            if not match:
                raise IngressError("CSV 引号位置错误")
            offset = match.end()
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        # 文件已经按 UTF-8 字节限量。仅在本次命令解析期间放宽解释器的字符上限。
        previous = csv.field_size_limit()
        try:
            if len(text) > previous:
                csv.field_size_limit(len(text))
            names = next(reader, [])
            _names(names)
            if columns and set(names) != columns.keys():
                raise IngressError("CSV 表头与映射的源列不一致")
            for row in reader:
                if len(row) != len(names):
                    raise IngressError(f"CSV 第 {reader.line_num} 行列数与表头不符")
                yield dict(zip(names, row))
        except csv.Error:
            raise IngressError(f"CSV 第 {reader.line_num} 行格式错误") from None
        finally:
            if len(text) > previous:
                csv.field_size_limit(previous)


def cursor_rows(cursor):
    """逐行读取已执行查询的 DB-API 游标。连接、事务和游标仍归调用方。"""
    if cursor.description is None:
        raise IngressError("游标没有查询结果")
    names = [col[0] for col in cursor.description]
    _names(names)
    while (row := cursor.fetchone()) is not None:
        if isinstance(row, Mapping):
            if row.keys() != set(names):
                raise IngressError("查询结果键与列名不一致")
            yield row
        else:
            if len(row) != len(names):
                raise IngressError("查询结果列数不一致")
            yield dict(zip(names, row))


@contextmanager
def _sqlite_connection():
    uri = Path(os.environ["SULIU_SOURCE_SQLITE"]).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        yield conn


def _sqlite(table, columns, count):
    with _sqlite_connection() as conn:
        # 限定表别名，避免 SQLite 把不存在的双引号列名读成字符串常量。
        def quote(name):
            return '"' + name.replace('"', '""') + '"'

        fields = ", ".join("s." + quote(k) for k in columns) or "*"
        query = f"SELECT {fields} FROM main.{quote(table)} AS s LIMIT ?"
        yield from cursor_rows(conn.execute(query, (count + 1,)))


@contextmanager
def _postgres_connection():
    dsn = os.environ["SULIU_SOURCE_POSTGRES_DSN"]
    if not dsn.strip():
        raise IngressError("未配置 PostgreSQL 来源")
    try:
        import psycopg
    except ImportError:
        raise IngressError("PostgreSQL 接入需要安装 psycopg 驱动") from None
    try:
        with psycopg.connect(dsn) as conn:
            conn.read_only = True
            yield conn
    except psycopg.Error:
        raise IngressError(
            "无法读取 PostgreSQL 来源，请核对连接、类型和读取权限"
        ) from None


_POSTGRES_TYPES = {
    "text": "text",
    "varchar": "text",
    "bpchar": "text",
    "bool": "boolean",
    "int2": "integer",
    "int4": "integer",
    "int8": "integer",
    "numeric": "decimal",
    "date": "date",
    "timestamptz": "instant",
    "json": None,
    "jsonb": None,
}


def _postgres(schema, table, columns, count):
    with _postgres_connection() as conn:
        from psycopg import sql
        from psycopg.types.json import set_json_loads

        allowed_types = {conn.adapters.types[t].oid for t in _POSTGRES_TYPES}
        set_json_loads(_json, context=conn)
        fields = (
            sql.SQL(", ").join(map(sql.Identifier, columns))
            if columns
            else sql.SQL("*")
        )
        query = sql.SQL("SELECT {} FROM {} LIMIT %s").format(
            fields, sql.Identifier(schema, table)
        )
        with conn.cursor(name="ingress") as cursor:
            cursor.execute(query, (count + 1,))
            if any(col.type_code not in allowed_types for col in cursor.description):
                raise IngressError(
                    "来源含未支持的 PostgreSQL 列类型，请使用明确转换的视图"
                )
            yield from cursor_rows(cursor)


_POSTGRES_OBJECTS = """
    SELECT c.oid, c.relname, CASE WHEN c.relkind IN ('v','m') THEN 'view' ELSE 'table' END AS kind
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname=%s AND c.relkind IN ('r','p','v','m')
        AND has_schema_privilege(n.oid,'USAGE')
        AND has_any_column_privilege(c.oid,'SELECT')
"""


def discover(driver, *, schema="public"):
    """仅在部署端列举授权范围内的对象名。不会自动提交、采样或创建来源。"""
    if driver == "postgres":
        with _postgres_connection() as conn:
            rows = conn.execute(
                "SELECT relname,kind FROM ("
                + _POSTGRES_OBJECTS
                + ") t ORDER BY relname",
                (schema,),
            ).fetchall()
    elif driver == "sqlite":
        with _sqlite_connection() as conn:
            rows = conn.execute(
                """SELECT name,type FROM main.sqlite_schema
                   WHERE type IN ('table','view') AND name NOT GLOB 'sqlite_*'
                   ORDER BY name"""
            ).fetchall()
    else:
        raise IngressError("此来源没有数据库目录")
    return [{"objectKey": name, "kind": kind} for name, kind in rows]


def describe_table(driver, table, namespace, object_key, *, schema="public"):
    """读取原生结构，不将本地表名、连接或文件路径作为对象标识发送。"""
    coverage = "complete"
    if driver == "postgres":
        with _postgres_connection() as conn:
            rows = conn.execute(
                """SELECT c.kind, a.attname, format_type(a.atttypid,a.atttypmod),
                          CASE WHEN n.nspname='pg_catalog' THEN t.typname END,
                          NOT a.attnotnull, has_table_privilege(c.oid,'SELECT')
                    FROM ("""
                + _POSTGRES_OBJECTS
                + """) c
                    JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
                    JOIN pg_catalog.pg_type t ON t.oid=a.atttypid
                    JOIN pg_catalog.pg_namespace n ON n.oid=t.typnamespace
                    WHERE c.relname=%s AND a.attnum>0 AND NOT a.attisdropped
                      AND has_column_privilege(c.oid,a.attnum,'SELECT')
                    ORDER BY a.attnum""",
                (schema, table),
            ).fetchall()
            if not rows:
                raise IngressError("该对象没有可观察的列")
            kind = rows[0][0]
            if not rows[0][-1]:
                coverage = "partial"
            fields = [
                ObservedField(
                    path=(name,),
                    native_type=native,
                    type=_POSTGRES_TYPES.get(key),
                    nullable=nullable,
                    **_postgres_precision(key, native),
                )
                for _, name, native, key, nullable, _ in rows
            ]
    elif driver == "sqlite":
        with _sqlite_connection() as conn:
            rows = conn.execute(
                """SELECT s.type,f.name,f.type,f.[notnull]
                   FROM main.sqlite_schema s, pragma_table_xinfo(s.name,'main') f
                   WHERE s.name=? AND s.type IN ('table','view')
                     AND s.name NOT GLOB 'sqlite_*' AND f.hidden<>1 ORDER BY f.cid""",
                (table,),
            ).fetchall()
            if not rows:
                raise IngressError("该对象没有可观察的列")
            kind = rows[0][0]
            fields = [
                ObservedField(
                    path=(name,),
                    native_type=native or "undeclared",
                    nullable=False if not_null else None,
                )
                for _, name, native, not_null in rows
            ]
    else:
        raise IngressError("此来源不支持数据库结构读取")
    return SchemaObservation(
        namespace=namespace,
        object_key=object_key,
        kind=kind,
        fields=fields,
        observed_at=datetime.now(UTC),
        coverage=coverage,
    )


def _postgres_precision(key, native):
    if key == "numeric" and (
        match := re.fullmatch(r"numeric\((\d+),(-?\d+)\)", native)
    ):
        return {"precision": int(match[1]), "scale": int(match[2])}
    if key == "timestamptz" and (
        match := re.fullmatch(r"timestamp(?:\((\d)\))? with time zone", native)
    ):
        return {"precision": int(match[1] or 6)}
    return {}


def describe_csv(path, namespace, object_key):
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        try:
            names = next(csv.reader(stream, strict=True), [])
        except csv.Error:
            raise IngressError("无法解释 CSV 表头") from None
    _names(names)
    return SchemaObservation(
        namespace=namespace,
        object_key=object_key,
        kind="csv",
        fields=[ObservedField(path=(k,), native_type="csv") for k in names],
        observed_at=datetime.now(UTC),
        coverage="complete",
    )


def _wire(value, limit):
    if value is None or type(value) is bool:
        return value
    if isinstance(value, str):
        if "\0" in value:
            raise IngressError("字段含不可存储的空字符")
        return value
    if type(value) is int:
        return str(value) if abs(value) > 2**53 - 1 else value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise IngressError("定点数必须有限")
        if max(value.adjusted(), -value.as_tuple().exponent) > limit:
            raise IngressError("定点数展开后超出字节上限")
        return format(value, "f")
    if isinstance(value, datetime):
        stamp = value.isoformat()
        # datetime 保留微秒值，不记录源字符串的位数。避免给整毫秒补上三位小数。
        if value.microsecond:
            fraction = f".{value.microsecond:06d}"
            stamp = stamp.replace(fraction, fraction.rstrip("0"), 1)
        try:
            scalar_value(_INSTANT, stamp)
        except ValueError:
            raise IngressError("时刻需要明确的时区偏移且精度至多为微秒") from None
        return stamp
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        if value:
            _names(value.keys())
        return {k: _wire(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_wire(v, limit) for v in value]
    raise IngressError("值类型不受支持，浮点数、二进制等须在来源侧明确转换")


def _typed(value, kind):
    if value is None or kind is None:
        return value
    if kind in ("object", "array"):
        if isinstance(value, str):
            value = _json(value)
        if isinstance(value, Mapping if kind == "object" else list):
            return value
    elif kind in ("text", "enum") and isinstance(value, str):
        return value
    elif kind == "boolean":
        if type(value) is bool:
            return value
        if isinstance(value, str) and value in ("true", "false"):
            return value == "true"
    elif kind == "decimal":
        if type(value) is int or isinstance(value, Decimal):
            return value
        if isinstance(value, str) and re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
            return value
    elif kind == "integer":
        try:
            integer_value(value)
            return value
        except ValueError:
            pass
    elif kind in ("date", "instant"):
        if type(value) is (date if kind == "date" else datetime):
            return value
        try:
            scalar_value(_DATE if kind == "date" else _INSTANT, value)
            return value
        except ValueError:
            pass
    raise IngressError(f"列值与声明类型 {kind} 不符")


def _member(row, columns, limit):
    if not isinstance(row, Mapping):
        raise IngressError("成员必须是对象")
    if not columns:
        return _wire(row, limit)
    result = {}
    for key, value in row.items():
        if key not in columns:
            raise IngressError("存在未声明的源列")
        col = columns[key]
        if isinstance(value, str):
            if value == col.missing:
                continue
            if value == col.null:
                value = None
        target = result
        for part in col.path[:-1]:
            target = target.setdefault(part, {})
        target[col.path[-1]] = _wire(_typed(value, col.type), limit)
    return result


def _limits(client, action="submit", operation_id="submitBatch"):
    spec = client.capabilities(operation=action)
    if (
        not client.supports(operation_id)
        or spec.get("version") != "v1"
        or not any(
            b["operationId"] == operation_id
            for op in spec.get("operations", [])
            if op["operation"] == action
            for b in op["bindings"]
        )
    ):
        if action == "submit":
            raise IngressError("当前身份和用途未发现 v1 批次提交能力")
        raise IngressError("当前身份和用途未发现结构观察登记能力")
    constraints = spec["constraints"]
    limits = constraints["maxMembers"], constraints["maxRequestBytes"]
    if any(type(n) is not int or n < 1 for n in limits):
        raise IngressError("平台未提供有效的成员和字节上限")
    return limits


def _submit(
    client,
    source,
    binding_revision,
    rows,
    columns,
    expected_count,
    submission_key,
    limits,
    segment=None,
    change=None,
):
    try:
        ref = str(UUID(str(source)))
    except ValueError:
        raise IngressError("来源引用必须是 UUID") from None
    if type(binding_revision) is not int or not 1 <= binding_revision < 2**63:
        raise IngressError("来源绑定版本无效")
    members = []
    body = {"bindingRevision": binding_revision, "members": members}
    if expected_count is not None:
        if type(expected_count) is not int or not 0 <= expected_count < 2**63:
            raise IngressError("应送数量无效")
        body["expectedCount"] = expected_count
    if submission_key is not None:
        if (
            not isinstance(submission_key, str)
            or not submission_key
            or "\0" in submission_key
        ):
            raise IngressError("送达编号无效")
        body["submissionKey"] = submission_key
    try:
        if change is not None:
            change = Change.model_validate(change)
            body["change"] = change.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
            if columns and change.action in {"patch", "remove"}:
                raise IngressError(
                    "局部修改与显式移除使用明确的字段路径和成员引用，不做列映射"
                )
        if segment is not None:
            segment = Segment.model_validate(segment)
            if not submission_key or (
                change and change.generation != segment.generation
            ):
                raise IngressError("分段须提供可信送达编号，变化和区间代次须一致")
            body["segment"] = segment.model_dump(mode="json", exclude_none=True)
    except ValidationError:
        raise IngressError("来源区间或变化清单无效") from None
    count, limit = limits
    # 按成员累计，避免迭代来源在最后一次编码之前无限增长。
    size = len(client.encode_body(body))
    if size > limit:
        raise IngressError("超出请求字节上限")
    for index, row in enumerate(rows, 1):
        if index > count:
            raise IngressError("超出单批成员上限")
        try:
            if change and change.action == "patch":
                if not isinstance(row, list):
                    raise IngressError("每个修改成员须提供操作数组")
                item = _wire(row, limit)
            else:
                item = _member(row, columns, limit)
            size += len(
                json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode()
            )
        except IngressError as error:
            raise IngressError(f"第 {index} 个成员，{error}") from None
        except (ValueError, RecursionError):
            raise IngressError(f"第 {index} 个成员无法无损编码") from None
        if size + index - 1 > limit:
            raise IngressError("超出请求字节上限")
        members.append(item)
    return client.call("submitBatch", path={"id": ref}, body=body)


def submit_rows(
    client: Client,
    source: str | UUID,
    binding_revision: int,
    rows: Iterable[Mapping | list],
    *,
    mapping: dict | None = None,
    expected_count: int | None = None,
    submission_key: str | None = None,
    segment: Segment | dict | None = None,
    change: Change | dict | None = None,
) -> dict:
    """按迭代顺序提交一批。保留缺席、重复和空批，未声明应送数时不推定完整。"""
    return _submit(
        client,
        source,
        binding_revision,
        rows,
        _columns(mapping) if mapping is not None else {},
        expected_count,
        submission_key,
        _limits(client),
        segment,
        change,
    )


def _cursor_value(value):
    if type(value) is int:
        return f"i:{value}"
    if isinstance(value, str):
        return "s:" + value
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return "t:" + value.astimezone(UTC).isoformat()
    raise IngressError("复合游标各分量须为整数、短文本或带时区的时刻")


def _resume_value(token):
    kind, _, value = token.partition(":")
    try:
        if kind == "s":
            return value
        if kind == "i":
            return integer_value(value)
        if kind == "t":
            return scalar_value(_INSTANT, value)
    except ValueError:
        pass
    raise IngressError("已证游标与当前读取方法不一致")


def submit_cursor_page(
    client: Client,
    source: str | UUID,
    binding_revision: int,
    read_page,
    *,
    generation: str,
    partition: str,
    keys: tuple[str, ...],
    submission_key: str,
    mapping=None,
    change=None,
) -> dict | None:
    """按已证复合游标读取一页。read_page(原生边界或 None, 上限) 返回同一快照内的有序行和独立应送数。"""
    _names(keys)
    if not 2 <= len(keys) <= 8 or isinstance(keys, str):
        raise IngressError("复合游标须声明排序列和同值时的唯一定位列")
    try:
        _POSITION.validate_python(generation)
        _POSITION.validate_python(partition)
    except ValidationError:
        raise IngressError("代次或分区标识无效") from None
    count, limit = _limits(client)
    progress = client.call(
        "inspectSourceProgress",
        path={"id": str(source)},
        params={
            "bindingRevision": binding_revision,
            "generation": generation,
            "partition": partition,
            "limit": 1,
        },
    )
    if progress["mode"] not in (None, "cursor"):
        raise IngressError("来源分区已采用其他位置协议")
    start = integer_value(progress["confirmedThrough"])
    if progress.get("gaps"):
        # 此适配器按成员计逻辑位置，恢复时不得覆盖已经在等待的后一个区间。
        count = min(count, integer_value(progress["gaps"][0]["end"]) - start)
    before = progress.get("resumeCursor")
    if (start > 0) != bool(before) or (before and len(before) != len(keys)):
        raise IngressError("已证游标与声明的列数不一致")
    prior = tuple(map(_resume_value, before)) if before else None
    rows, expected = read_page(prior, count)
    if type(expected) is not int or not 0 <= expected <= count:
        raise IngressError("须提供独立核实的单页应送数并遵守平台上限")
    page = []
    for row in rows:
        if (
            not isinstance(row, Mapping)
            or len(page) >= expected
            or any(k not in row for k in keys)
        ):
            raise IngressError("来源页超量或缺少排序列")
        point = tuple(row[k] for k in keys)
        after = [_cursor_value(v) for v in point]
        if prior is not None and (
            any(type(a) is not type(b) for a, b in zip(prior, point, strict=True))
            or point <= prior
        ):
            raise IngressError("来源须在同一全序下严格递增，不能跳过同值成员")
        page.append(row)
        prior = point
    if len(page) != expected:
        raise IngressError("来源页不完整")
    if not page:
        return None
    return _submit(
        client,
        source,
        binding_revision,
        page,
        _columns(mapping) if mapping is not None else {},
        expected,
        submission_key,
        (count, limit),
        {
            "mode": "cursor",
            "generation": generation,
            "partition": partition,
            "start": start,
            "end": start + expected,
            "before": before,
            "after": after,
        },
        change,
    )


def compare_snapshots(
    previous,
    current,
    *,
    keys: tuple[str, ...],
    previous_count: int,
    current_count: int,
    authoritative: bool = False,
):
    """部署侧比较同一范围的完整快照。只列出候选差异，采用和删除仍由签发契约及明确提交决定。"""
    _names(keys)
    if isinstance(keys, str) or type(authoritative) is not bool:
        raise IngressError("须明确声明成员定位列和范围权威性")

    def index(rows, expected):
        if type(expected) is not int or expected < 0:
            raise IngressError("快照须有独立应送数")
        entries = {}
        for row in rows:
            if not isinstance(row, Mapping) or len(entries) >= expected:
                raise IngressError("快照成员格式或数量不符")
            key = tuple(row.get(name) for name in keys)
            if any(type(v) not in (str, int) or v == "" for v in key) or key in entries:
                raise IngressError("快照键须是唯一且不为空的整数或文本组合")
            entries[key] = row
        if len(entries) != expected:
            raise IngressError("快照未覆盖完整范围")
        return entries

    def signature(value):
        # 缺键、空值、数字与布尔值必须保留原本区别。字典顺序不参与判断。
        if isinstance(value, Mapping):
            if value:
                _names(value.keys())
            return {k: signature(v) for k, v in value.items()}
        if isinstance(value, list):
            return [signature(v) for v in value]
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise IngressError("定点数必须有限")
            return Decimal, value.as_tuple()
        return type(value), _wire(value, 0)

    old = index(previous, previous_count)
    new = index(current, current_count)
    delta = {"added": [], "changed": [], "absent": [], "removed": []}
    for key, row in new.items():
        if key not in old:
            delta["added"].append(row)
        elif signature(old[key]) != signature(row):
            delta["changed"].append((old[key], row))
    for key, row in old.items():
        if key not in new:
            delta["removed" if authoritative else "absent"].append(row)
    return delta


def _record_observation(client, observation, limit):
    record = SchemaObservation.model_validate(observation)
    body = {
        "observation": record.model_dump(mode="json", by_alias=True, exclude_none=True)
    }
    if len(client.encode_body(body)) > limit:
        raise IngressError("结构观察超出请求字节上限")
    return client.call("recordSchemaObservation", body=body)


def record_observation(client: Client, observation: SchemaObservation | dict) -> dict:
    """独立适配器凭公开的结构契约登记元数据，不需要批次提交权限。"""
    _, limit = _limits(client, "manage_source_metadata", "recordSchemaObservation")
    return _record_observation(client, observation, limit)


def _metadata(argv):
    discover_only = argv[0] == "discover"
    parser = argparse.ArgumentParser(
        prog=f"python -m suliu.ingress {argv[0]}",
        allow_abbrev=False,
        exit_on_error=False,
    )
    adapters = ["postgres", "sqlite"]
    parser.add_argument(
        "kind", choices=adapters if discover_only else adapters + ["csv", "json"]
    )
    parser.add_argument("--schema", help="PostgreSQL 模式名，默认 public")
    if not discover_only:
        parser.add_argument("--namespace", help="对外登记的命名空间")
        parser.add_argument("--object-key", help="对外登记的对象定位键")
        inputs = parser.add_mutually_exclusive_group(required=True)
        inputs.add_argument("--file", help="CSV 文件或一份 JSON 结构观察")
        inputs.add_argument("--table", help="部署端表名或视图名")
    try:
        args, extra = parser.parse_known_args(argv[1:])
    except argparse.ArgumentError:
        parser.error("参数格式有误，请用 --help 检查")
    if extra or (
        args.schema is not None and (args.kind != "postgres" or not args.schema)
    ):
        parser.error("请核对参数，只有 PostgreSQL 支持 --schema")
    if not discover_only:
        if (args.kind in adapters) != bool(args.table):
            parser.error("数据库使用 --table，文件使用 --file")
        if args.kind == "json":
            if args.namespace is not None or args.object_key is not None:
                parser.error("JSON 结构清单应已包含 namespace 和 objectKey")
        elif not (args.namespace and args.object_key):
            parser.error("需要 --namespace 及 --object-key 指定公开定位")
    try:
        if discover_only:
            result = discover(args.kind, schema=args.schema or "public")
        else:
            client = Client.from_env()
            _, limit = _limits(
                client, "manage_source_metadata", "recordSchemaObservation"
            )
            if args.kind == "json":
                proposal = _json(_read(None if args.file == "-" else args.file, limit))
            elif args.kind == "csv":
                proposal = describe_csv(args.file, args.namespace, args.object_key)
            else:
                proposal = describe_table(
                    args.kind,
                    args.table,
                    args.namespace,
                    args.object_key,
                    schema=args.schema or "public",
                )
            result = _record_observation(client, proposal, limit)
    except IngressError as error:
        print(error, file=sys.stderr)
        return 1
    except SuliuError as error:
        print(
            f"平台请求失败，{error.reason}，排查引用 {error.request_ref}",
            file=sys.stderr,
        )
        return 1
    except (OSError, KeyError, ValueError, sqlite3.Error):
        print("无法确认来源结构，请核对本地配置和结构声明", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _declaration(path, limit):
    if path is None:
        return None
    value = _json(_read(path, limit))
    if not isinstance(value, dict):
        raise IngressError("区间和变化声明须为 JSON 对象")
    return value


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in {"discover", "observe"}:
        return _metadata(argv)
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False, exit_on_error=False
    )
    parser.add_argument("kind", choices=["json", "jsonl", "csv", "sqlite", "postgres"])
    parser.add_argument("--source", required=True, help="已登记的来源 UUID")
    parser.add_argument(
        "--binding-revision", required=True, type=int, help="来源绑定版"
    )
    parser.add_argument("--expected-count", type=int, help="有独立依据的应送数量")
    parser.add_argument("--submission-key", help="仅供已约定可信编号的来源")
    parser.add_argument(
        "--segment", help="UTF-8 来源区间 JSON 文件，须同时提供可信送达编号"
    )
    parser.add_argument("--change", help="UTF-8 变化声明 JSON 文件，与签发契约匹配")
    parser.add_argument("--mapping", help="UTF-8 列映射 JSON 文件")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", help="UTF-8 输入文件，- 从标准输入读取")
    group.add_argument("--table", help="本地已配置数据库中的表名或视图名")
    parser.add_argument("--schema", help="PostgreSQL 模式名，默认 public")
    try:
        args, extra = parser.parse_known_args(argv)
    except argparse.ArgumentError:
        parser.error("参数格式有误，请用 --help 检查")
    if extra:
        parser.error("存在不支持的参数，数据库连接只从本地环境读取")
    if (args.kind in ("sqlite", "postgres")) != bool(args.table) or not (
        args.table or args.file
    ):
        parser.error("数据库使用 --table，文件使用 --file")
    if args.schema is not None and (args.kind != "postgres" or not args.schema):
        parser.error("--schema 仅供 PostgreSQL 使用，不能为空")
    try:
        client = Client.from_env()
        count, limit = _limits(client)
        columns = (
            _columns(_json(_read(args.mapping, limit)))
            if args.mapping is not None
            else {}
        )
        if args.kind == "sqlite":
            rows = _sqlite(args.table, columns, count)
        elif args.kind == "postgres":
            rows = _postgres(args.schema or "public", args.table, columns, count)
        else:
            rows = _file_rows(args.kind, args.file, limit, columns)
        with closing(rows):
            reply = _submit(
                client,
                args.source,
                args.binding_revision,
                rows,
                columns,
                args.expected_count,
                args.submission_key,
                (count, limit),
                _declaration(args.segment, limit),
                _declaration(args.change, limit),
            )
    except IngressError as error:
        print(error, file=sys.stderr)
        return 1
    except SuliuError as error:
        print(
            f"平台请求失败，{error.reason}，排查引用 {error.request_ref}",
            file=sys.stderr,
        )
        return 1
    except (OSError, KeyError, ValueError, sqlite3.Error):
        print("无法读取来源，请核对本地配置、连接、类型和读取权限", file=sys.stderr)
        return 1
    print(json.dumps(reply))
    return 3 if reply["coverage"] == "partial" else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
