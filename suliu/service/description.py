"""公开单切面结构。只从已核字段构造描述，不采样、不公开物理列。"""

from ..computation.plan import Result
from ..model.descriptor import (
    Array,
    DataDescriptor,
    DecimalType,
    Integer,
    Record,
    leaf_paths,
)

ENCODING = {
    "integer": "base10-string",
    "decimal": "fixed-point-string",
    "instant": "iso8601-with-offset",
    "date": "iso8601-date",
    "boolean": "json-boolean",
    "text": "string",
    "enum": "string",
    "array": "ordered-array",
    "object": "keyed-object",
    "missing": "absent-key",
    "null": "json-null",
}


def calculation_input(p):
    """只描述输入侧可见的操作，执行和组合另按本次绑定核准。"""
    return {
        "project": sorted(p.project),
        "expression": sorted(p.expression),
        "masks": sorted(p.masks, key=lambda m: (m.path, m.method, m.scale)),
        "filters": [
            c.model_copy(update={"value": str(c.value)}) if type(c.value) is int else c
            for c in p.filters
        ],
        "count": p.count,
    }


def published(model: DataDescriptor, visible):
    def prune(value, path):
        if isinstance(value, Record) and value.fields:
            fields = select(value.fields, path)
            return value.model_copy(update={"fields": fields}) if fields else None
        if isinstance(value, Array):
            child = prune(value.items, path)
            return value.model_copy(update={"items": child}) if child else None
        return value if path in visible else None

    def select(fields, path):
        result = {}
        for key, node in fields.items():
            value = prune(node.value, (*path, key))
            if value is not None:
                result[key] = node.model_copy(update={"value": value})
        return result

    return DataDescriptor(
        fields=select(model.fields, ()),
        grain=model.grain,
        ordered=model.ordered,
        key=model.key if set(model.key) <= visible else (),
    )


def output_description(result: Result, visible) -> DataDescriptor:
    """解码所需结构随获准值返回，来源的显示名和释义另受说明范围限制。"""

    def describe(node, path):
        if visible.issuperset(leaf_paths(node.value, path)):
            return node
        return node.model_copy(
            update={"label": None, "meaning": None, "value": nested(node.value, path)}
        )

    def nested(value, path):
        if isinstance(value, Array):
            return value.model_copy(update={"items": nested(value.items, path)})
        if isinstance(value, Record):
            return value.model_copy(
                update={
                    "fields": {
                        k: describe(child, (*path, k))
                        for k, child in value.fields.items()
                    }
                }
            )
        return value

    model = result.descriptor
    return model.model_copy(
        update={
            "fields": {
                out.key: describe(model.fields[out.key], out.path)
                for out in result.bound.plan.outputs
            }
        }
    )


def _encode(value, raw):
    if raw is None:
        return None
    if isinstance(value, (Integer, DecimalType)):
        return str(raw)
    if isinstance(value, Array):
        return [_encode(value.items, item) for item in raw]
    if isinstance(value, Record):
        return {
            k: _encode(value.fields[k].value, item)
            for k, item in raw.items()
            if k in value.fields
        }
    return raw


def encode_members(result: Result):
    return encode_rows(result.descriptor, result.read.members)


def encode_rows(descriptor, rows):
    fields = descriptor.fields
    return [
        {
            key: _encode(fields[key].value, value)
            for key, value in row.items()
            if key in fields
        }
        for row in rows
    ]
