"""为存储层提供的单个逻辑输入绑定并执行 PostgreSQL 计划。"""

from psycopg import sql
from psycopg.types.json import Jsonb

from .. import storage
from ..database import Session
from ..model.validation import Predicate
from .plan import Bound, CalculationError, Plan, Result, bind_slice


def _outcomes(test, eligibility):
    # NULL 入选资格不能当成未入选，已入选才分通过、失败和未判。
    passed = sql.SQL("passed") if test else sql.SQL("TRUE")
    eligible = sql.SQL("eligible") if eligibility else sql.SQL("TRUE")
    return sql.SQL("""CASE WHEN {0} IS NULL THEN 'undetermined' WHEN NOT {0} THEN 'excluded'
        WHEN {1} THEN 'passed' WHEN NOT {1} THEN 'failed' ELSE 'unknown' END""").format(
        eligible, passed
    )


def observe_values(tx: Session, descriptor, members, test, eligibility):
    """内存合并后的成员沿用已核准输入的 SQL 类型和三值逻辑。"""
    params = {"members": Jsonb(members)}
    columns = [
        sql.SQL("position"),
        *storage.predicate_columns(descriptor, test, eligibility, params),
    ]
    stmt = sql.SQL("""SELECT {} FROM (SELECT {} FROM jsonb_array_elements(%(members)s)
        WITH ORDINALITY AS candidate(payload,position)) checked ORDER BY position""").format(
        _outcomes(test, eligibility), sql.SQL(",").join(columns)
    )
    return [r[0] for r in tx.execute(stmt, params)]


def observe(
    tx: Session,
    fixed: storage.FixedSlice,
    key,
    test: Predicate | None,
    eligibility: Predicate | None = None,
    positions=None,
):
    """一次读取核实表示、获准范围、组合键和三值谓词。无成员离开数据库。"""
    relation = storage.open_relation(
        tx, fixed, key, (), test=test, eligibility=eligibility
    )
    unique = sql.SQL("TRUE")
    if key:
        columns = [
            storage.comparable(relation.columns[p], fixed.descriptor.field(p).value)
            for p in key
        ]
        unique = sql.SQL(
            "NOT EXISTS (SELECT 1 FROM scan GROUP BY {} HAVING count(*)>1)"
        ).format(sql.SQL(",").join(columns))
    take = sql.SQL("TRUE")
    if positions is not None:
        take = sql.SQL("position=ANY(%(inspect)s::bigint[])")
        relation.params["inspect"] = list(positions)
    statement = relation.query + sql.SQL("""
        SELECT (SELECT count(*) FROM input), count(*), {},
            array_agg({} ORDER BY position) FILTER (WHERE {}) FROM scan
    """).format(unique, _outcomes(test, eligibility), take)
    physical, admitted, valid, outcomes = tx.execute(
        statement, relation.params
    ).fetchone()
    if physical != len(fixed.positions):
        raise storage.ReadError("representation_incomplete")
    if admitted != physical:
        raise storage.ReadError("selection_not_admitted")
    if not valid:
        raise CalculationError("duplicate_key")
    return outcomes or []


def plan_evaluation(bound: Bound, fixed: storage.FixedSlice, max_members: int) -> int:
    if len(fixed.positions) > max_members:
        raise storage.ReadError("input_limit")
    if bound.plan.require_complete and fixed.coverage != "complete":
        raise CalculationError("incomplete_input")
    # 消重会为每个输出增加辅助列，计算投影宽度时需一并计入。
    width = len(bound.plan.outputs) * (3 if bound.plan.distinct else 1) + 1
    if max(width, len(set(bound.plan.projections + bound.plan.expressions)) + 1) > 1664:
        raise CalculationError("unsupported_width")
    return (
        min(max_members, bound.plan.limit)
        if bound.plan.limit is not None
        else max_members
    )


def _projection(bound, columns):
    values = []
    for i, out in enumerate(bound.plan.outputs):
        left = columns[out.path]
        value = left
        if out.add:
            right = columns[out.add]
            spec = bound.descriptor.fields[out.key].value
            # SQL NULL 表示缺键，JSON null 是存在的值。numeric 转字符串保留小数位。
            value = sql.SQL("""CASE WHEN {0} IS NULL OR {1} IS NULL THEN NULL
                WHEN {0}='null'::jsonb OR {1}='null'::jsonb THEN 'null'::jsonb
                ELSE to_jsonb((({2}+{3})::numeric({4},{5}))::text) END""").format(
                left,
                right,
                storage.comparable(left, spec),
                storage.comparable(right, spec),
                spec.precision,
                spec.scale,
            )
        values.append(sql.SQL("{} AS {}").format(value, sql.Identifier(f"o{i}")))
    return sql.SQL("SELECT position, {} FROM scan").format(sql.SQL(",").join(values))


def _query(bound, relation, max_bytes):
    projection = _projection(bound, relation.columns)
    cells = []
    equality = []
    for i, (key, field) in enumerate(bound.descriptor.fields.items()):
        column = sql.Identifier(f"o{i}")
        name = f"k{i}"
        relation.params[name] = key
        cells.append(sql.SQL("({}::text,{})").format(sql.Placeholder(name), column))
        if bound.plan.distinct:
            equality.extend(
                (
                    sql.SQL("{} IS NULL").format(column),
                    storage.comparable(column, field.value),
                )
            )
    chosen = sql.SQL("SELECT * FROM projected")
    duplicates = sql.SQL("NULL")
    if equality:
        duplicates = sql.SQL("duplicates")
        # 按既有出现顺序保留首个代表值，不能凭物理位置对外承诺无序集的次序。
        chosen = sql.SQL("""
            SELECT projected.*, groups.duplicates FROM projected
            JOIN (SELECT min(position) AS position,
                         CASE WHEN count(*)>1 THEN array_agg(position ORDER BY position) END AS duplicates
                  FROM projected GROUP BY {}) AS groups USING (position)
        """).format(sql.SQL(",").join(equality))
    relation.params["max_bytes"] = max_bytes
    return sql.SQL("""
        WITH projected AS ({}), chosen AS ({}), output AS (
            SELECT position, {} AS duplicates, (SELECT coalesce(jsonb_object_agg(k,v),'{{}}'::jsonb)
                FROM (VALUES {}) AS items(k,v) WHERE v IS NOT NULL) AS payload
            FROM chosen ORDER BY position LIMIT %(take)s
        )
        SELECT position, CASE WHEN sum(octet_length(payload::text)+2) OVER (ORDER BY position)
                <= %(max_bytes)s THEN payload END AS payload, duplicates FROM output
    """).format(projection, chosen, duplicates, sql.SQL(",").join(cells))


def evaluate(
    tx: Session,
    plan: Plan,
    fixed: storage.FixedSlice,
    *,
    role: str,
    ordinal: int,
    max_members: int,
    max_bytes: int,
) -> Result:
    bound = bind_slice(plan, fixed, role, ordinal)
    limit = plan_evaluation(bound, fixed, max_members)
    relation = storage.open_relation(tx, fixed, plan.projections, plan.expressions)
    query = _query(bound, relation, max_bytes)
    read = storage.read_rows(
        tx,
        relation,
        query,
        fixed,
        tuple((key,) for key in bound.descriptor.fields),
        limit,
    )
    if any(row is None for row in read.members) or max_bytes < 2:
        raise CalculationError("response_limit")
    if read.truncated and plan.require_complete:
        raise CalculationError("output_limit")
    coverage = "partial" if read.truncated else fixed.coverage
    actual = bound.descriptor.model_copy(update={"coverage": coverage})
    return Result(bound, actual, read)
