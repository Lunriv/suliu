"""将固定版的一个成员端嵌入调用图，保留参数来源、公共前驱和准入条件。"""

from .logic import Call, Computation, Convert, Include, ParameterRef, Project, Values
from .planning import Route
from .refs import LogicError, PortRef
from .relation_types import Aggregate, Join


def _pick(route: Route):
    by_node = {}
    for ref, step in route.steps.items():
        by_node.setdefault(ref.node, []).append(step)
    for steps in by_node.values():
        node = steps[0].node
        if isinstance(node, (Project, Values)):
            yield node.model_copy(update={"ports": tuple(item.port for item in steps)})
        else:
            yield node


def _rewrite(node, source, name, params):
    def expr(value):
        if isinstance(value, Call):
            return value.model_copy(update={"args": tuple(expr(v) for v in value.args)})
        if isinstance(value, Convert):
            return value.model_copy(update={"operand": expr(value.operand)})
        if isinstance(value, ParameterRef):
            return ParameterRef(parameter=params[value.parameter])
        if isinstance(value, PortRef):
            return source(value)
        return value

    def column(c):
        return c.model_copy(update={"expr": expr(c.expr)})

    values = {"key": name}
    if isinstance(node, Join):
        values.update(left=source(node.left), right=source(node.right))
    elif isinstance(node, Values):
        values["ports"] = tuple(column(c) for c in node.ports)
    else:
        values["source"] = source(node.source)
        if isinstance(node, Project):
            values["ports"] = tuple(
                port.model_copy(
                    update={
                        "predicate": expr(port.predicate),
                        "outputs": tuple(column(c) for c in port.outputs),
                    }
                )
                for port in node.ports
            )
    return node.model_copy(update=values)


def compose(
    definition: Computation, route: Route, includes: list[tuple[Include, Route]]
) -> Computation:
    """私有名字只在本次展开有效。父定义的可见端保持不变。"""
    params = {p.key: p for p in definition.parameters}
    # 保留本级对外声明。按端展开只裁计算步骤，实参取用范围由 plan 确定。
    internal = {edge.slot for edge in definition.includes}
    requirements = dict(route.requirements)
    remap = {}
    guards = {}
    nodes = []
    local_keys = {n.key for n in definition.nodes}

    for i, (edge, child) in enumerate(includes):
        endpoint = child.exports[edge.output]
        original = child.steps[endpoint.source].node
        if (
            isinstance(original, Values)
            or isinstance(original, Aggregate)
            and original.scalar
        ):
            raise LogicError("members_required", ("includes", i))
        wiring = {w.slot: w.source for w in edge.inputs}
        if set(wiring) != set(child.inputs) or len(wiring) != len(edge.inputs):
            raise LogicError("invalid_input_wiring", ("includes", i))
        if set(edge.parameters) != set(child.parameters) or any(
            params[parent].spec != child.parameters[key]
            for key, parent in edge.parameters.items()
        ):
            raise LogicError("invalid_parameter_wiring", ("includes", i))
        for key, req in child.requirements.items():
            actual = wiring[key]
            expected = req.model_copy(update={"source": actual})
            if requirements.setdefault(actual, expected) != expected:
                raise LogicError("incompatible_requirements", ("includes", i))
        names = {}
        for ref in child.steps:
            if ref.node not in names:
                key = f"@{i}/{ref.node}"
                while key in local_keys:
                    key = "@" + key
                names[ref.node] = key
                local_keys.add(key)

        def resolve(src, names=names, wiring=wiring):
            if isinstance(src, PortRef):
                return PortRef(node=names[src.node], port=src.port)
            return wiring[src]

        remap[edge.slot] = resolve(endpoint.source)
        guards[edge.slot] = tuple(resolve(ref) for ref in endpoint.requires)
        nodes.extend(
            _rewrite(n, resolve, names[n.key], edge.parameters) for n in _pick(child)
        )

    for slot in definition.requirements:
        if requirements.setdefault(slot.source, slot) != slot:
            raise LogicError("incompatible_requirements", ("requirements",))
    local_params = {p: p for p in params}
    nodes.extend(
        _rewrite(n, lambda ref: remap.get(ref, ref), n.key, local_params)
        for n in _pick(route)
    )
    exports = []
    for key, output in route.exports.items():
        extra = tuple(r for s in route.for_output(key) for r in guards.get(s, ()))
        exports.append(
            output.model_copy(update={"requires": (*output.requires, *extra)})
        )
    return Computation(
        inputs=tuple(r for r in definition.inputs if r not in internal),
        requirements=tuple(requirements.values()),
        parameters=definition.parameters,
        nodes=nodes,
        outputs=exports,
    )
