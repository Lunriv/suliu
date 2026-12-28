"""部署侧把一次有界读取作为一个已绑定来源的普通 JSON 批次提交。"""

import argparse
import csv
import io
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from .client import Client, SuliuError
from .model.descriptor import Instant, Name, Scalar, integer_value
from .model.validation import scalar_value


class IngressError(ValueError):
    """本地拒绝原因，不包含原值、连接信息或驱动错误。"""


class _Column(BaseModel, extra="forbid"):
    path: list[Name] = Field(default_factory=list, min_length=1)
    type: (
        Literal[
            "text",
            "enum",
            "boolean",
            "integer",
            "decimal",
            "date",
            "instant",
            "object",
            "array",
        ]
        | None
    ) = None
    null: Name | None = None
    missing: Name | None = None


_COLUMNS = TypeAdapter(dict[Name, _Column])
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


def _sqlite(table, columns, count):
    uri = Path(os.environ["SULIU_SOURCE_SQLITE"]).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")

        # 限定表别名，避免 SQLite 把不存在的双引号列名读成字符串常量。
        def quote(name):
            return '"' + name.replace('"', '""') + '"'

        fields = ", ".join("s." + quote(k) for k in columns) or "*"
        query = f"SELECT {fields} FROM main.{quote(table)} AS s LIMIT ?"
        yield from cursor_rows(conn.execute(query, (count + 1,)))


def _postgres(schema, table, columns, count):
    dsn = os.environ["SULIU_SOURCE_POSTGRES_DSN"]
    if not dsn.strip():
        raise IngressError("未配置 PostgreSQL 来源")
    try:
        import psycopg
        from psycopg import sql
        from psycopg.types.json import set_json_loads
    except ImportError:
        raise IngressError("PostgreSQL 接入需要安装 psycopg 驱动") from None

    allowed_types = {
        psycopg.adapters.types[t].oid
        for t in (
            "text",
            "varchar",
            "bpchar",
            "bool",
            "int2",
            "int4",
            "int8",
            "numeric",
            "date",
            "timestamptz",
            "json",
            "jsonb",
        )
    }
    try:
        with psycopg.connect(dsn) as conn:
            conn.read_only = True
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
                if any(
                    col.type_code not in allowed_types for col in cursor.description
                ):
                    raise IngressError(
                        "来源含未支持的 PostgreSQL 列类型，请使用明确转换的视图"
                    )
                yield from cursor_rows(cursor)
    except psycopg.Error:
        raise IngressError(
            "无法读取 PostgreSQL 来源，请核对连接、类型和读取权限"
        ) from None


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


def _limits(client):
    spec = client.capabilities(operation="submit")
    if (
        not client.supports("submitBatch")
        or spec.get("version") != "v1"
        or not any(
            b["operationId"] == "submitBatch"
            for op in spec.get("operations", [])
            if op["operation"] == "submit"
            for b in op["bindings"]
        )
    ):
        raise IngressError("当前身份和用途未发现 v1 批次提交能力")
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
    count, limit = limits
    # 按成员累计，避免迭代来源在最后一次编码之前无限增长。
    size = len(client.encode_body(body))
    if size > limit:
        raise IngressError("超出请求字节上限")
    for index, row in enumerate(rows, 1):
        if index > count:
            raise IngressError("超出单批成员上限")
        try:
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
    rows: Iterable[Mapping],
    *,
    mapping: dict | None = None,
    expected_count: int | None = None,
    submission_key: str | None = None,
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
    )


def main(argv=None):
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
