"""从实际端推导跨输入作用。并列端不互相使用，联合授权不能由相同字段名推导。"""

from dataclasses import dataclass

from .logic import Projection
from .planning import Route
from .refs import InputRef, LogicError, PortRef
from .relation_types import Aggregate, Join


@dataclass(frozen=True)
class Interaction:
    operation: str
    left: InputRef
    right: InputRef
    site: PortRef | None = None
    keys: tuple = ()


def _column(route, source, path):
    """匹配路径可经无损别名、分组键或已发出的关联字段回指，不把计算值伪装成原键。"""
    while isinstance(source, PortRef):
        step = route.steps[source]
        if isinstance(step.port, Projection):
            out = next((c for c in step.port.outputs if c.key == path[0]), None)
            if not out or not isinstance(out.expr, tuple) or step.port.unnest:
                raise LogicError("unproven_match_key", path)
            path = (*out.expr, *path[1:])
            source = step.node.source
        else:
            node = step.node
            columns = node.groups if isinstance(node, Aggregate) else node.outputs
            col = next((c for c in columns if c.key == path[0]), None)
            if not col:
                raise LogicError("unproven_match_key", path)
            path = (*col.path, *path[1:])
            source = getattr(node, col.side) if isinstance(node, Join) else node.source
    return source, path


def _side(route, source, keys):
    origins = tuple(_column(route, source, path) for path in keys)
    roles = {s for s, _ in origins} if origins else set(route.sources(source))
    if len(roles) != 1:
        raise LogicError("ambiguous_match_origin", ("on",))
    return roles.pop(), tuple(p for _, p in origins)


def member_source(route, source):
    """仅筛选、别名和逐行变换保留来源成员。子项和消重后的出现需另有身份证据。"""
    while isinstance(source, PortRef):
        step = route.steps[source]
        if (
            not isinstance(step.port, Projection)
            or step.port.distinct
            or step.port.unnest
        ):
            raise LogicError("member_identity_required", (source.node, source.port))
        source = step.node.source
    return source


def required(route: Route, domains):
    """端内标量作为条件与作为值需分别允许。一个关系的许可不会传到下一个关系。"""
    needs = {}

    def pair(left, right, operation, *, skip=None):
        for a in left:
            for b in right:
                if a != b and domains[a] != domains[b] and (a, b) != skip:
                    needs[Interaction(operation, a, b)] = None

    for ref, step in route.steps.items():
        node = step.node
        if isinstance(node, Join):
            a, first = _side(route, node.left, [x.left for x in node.on])
            b, second = _side(route, node.right, [x.right for x in node.on])
            needs[Interaction("join", a, b, ref, (first, second))] = None
            pair(
                route.sources(node.left),
                route.sources(node.right),
                "value",
                skip=(a, b),
            )
        elif step.port is not None:
            rows = (
                route.sources(node.source) if isinstance(step.port, Projection) else ()
            )
            prior = []
            for term in step.operands:
                if not isinstance(term.source, PortRef) or (
                    rows and term.source == node.source
                ):
                    continue
                parents = route.sources(term.source)
                kind = "condition" if term.use == "condition" else "value"
                pair(parents, rows, kind)
                for earlier in prior:
                    pair(earlier, parents, kind)
                prior.append(parents)
    for port in route.exports.values():
        for guard in port.requires:
            pair(route.sources(guard), route.sources(port.source), "condition")
    return tuple(needs)
