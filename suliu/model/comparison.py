"""方向固定为写方产生的值能否由读方按要求解释。"""

from typing import Literal

from .descriptor import (
    Array,
    ChangePolicy,
    DataDescriptor,
    DecimalType,
    Enumeration,
    Instant,
    Integer,
    Numeric,
    Path,
    Record,
    Spec,
    Value,
    leaf_paths,
)


class Operation(Spec):
    action: Literal[
        "read",
        "equality",
        "range",
        "add",
        "order",
        "coverage",
        "append",
        "replace",
        "patch",
        "remove",
    ] = "read"
    path: Path | None = None


def predicate_operation(path, op) -> Operation:
    if op in ("missing", "null"):
        return Operation(path=path)
    return Operation(action="equality" if op == "eq" else "range", path=path)


class Difference(Spec):
    operation: Operation
    path: tuple[str, ...]
    reason: str
    status: Literal["conflict", "unknown"]


def compare_contract(
    writer: DataDescriptor,
    reader: DataDescriptor,
    operations: tuple[Operation, ...],
    *,
    writer_changes: ChangePolicy | None = None,
    reader_changes: ChangePolicy | None = None,
) -> list[Difference]:
    differences = []

    def report(path, reason, unknown=False):
        differences.append(
            Difference(
                operation=operation,
                path=path,
                reason=reason,
                status="unknown" if unknown else "conflict",
            )
        )

    def property_change(path, prop, old, new):
        if old != new:
            report(path, prop, old is None or new is None)

    def compare_value(a: Value, b: Value, path, remaining):
        if a.type != b.type:
            report(path, "type")
            return
        if isinstance(a, Record):
            if not remaining and operation.action not in (
                "read",
                "append",
                "replace",
                "patch",
            ):
                report(path, "unsupported_comparison")
                return
            fields(a.fields, b.fields, path, remaining)
            return
        if remaining:
            report(path, "unsupported_path")
            return
        if isinstance(a, Array):
            if operation.action not in ("read", "append", "replace", "patch"):
                report(path, "unsupported_comparison")
                return
            if a.item_nullable and not b.item_nullable:
                report(path, "item_nullable")
            compare_value(a.items, b.items, (*path, "[]"), ())
            return
        if operation.action == "range" and a.type not in (
            "integer",
            "decimal",
            "date",
            "instant",
        ):
            report(path, "unsupported_range")
        if operation.action == "add":
            if not isinstance(a, DecimalType):
                report(path, "unsupported_addition")
            elif a.additive is False or b.additive is False:
                report(path, "not_additive")
            elif not all(
                (a.dimension, b.dimension, a.unit, b.unit, a.additive, b.additive)
            ):
                report(path, "unproven_addition", True)
        if isinstance(a, Numeric):
            property_change(path, "dimension", a.dimension, b.dimension)
            property_change(path, "unit", a.unit, b.unit)
        if isinstance(a, Integer) and (a.minimum < b.minimum or a.maximum > b.maximum):
            report(path, "integer_range")
        if isinstance(a, DecimalType) and b.additive:
            property_change(path, "additive", a.additive, b.additive)
        if isinstance(a, DecimalType) and (
            a.scale > b.scale or a.precision - a.scale > b.precision - b.scale
        ):
            report(path, "decimal_precision")
        if isinstance(a, Instant) and a.precision > b.precision:
            report(path, "instant_precision")
        if isinstance(a, Enumeration):
            if a.vocabulary != b.vocabulary:
                report(path, "vocabulary")
            if not set(a.values).issubset(b.values):
                report(path, "enum")

    def fields(left, right, parent, remaining):
        names = remaining[:1] if remaining else sorted(left.keys() | right.keys())
        for name in names:
            a, b = left.get(name), right.get(name)
            path = (*parent, name)
            if not b:
                report(path, "undeclared_field", True)
            elif not a:
                if b.required or remaining:
                    report(path, "missing_field")
            else:
                if b.required and not a.required:
                    report(path, "required")
                if a.nullable and not b.nullable:
                    report(path, "nullable")
                property_change(path, "meaning", a.meaning, b.meaning)
                compare_value(a.value, b.value, path, remaining[1:])

    def change_paths():
        # 变化资格来自签发的来源契约，不能根据快照主键推断跨批定位能力。
        action = operation.action
        a, b = writer_changes, reader_changes
        if not a and not b:
            report((), "change_contract_required", True)
            return ()
        if not a or not b or action not in a.actions or action not in b.actions:
            report((), "change_not_supported")
            return ()
        for prop in ("identity", "intent_scope", "atomic"):
            property_change((), prop, getattr(a, prop), getattr(b, prop))
        if action != "patch":
            if operation.path:
                report(operation.path, "unexpected_path")
            return ((),) if action != "remove" else ()
        required = (operation.path,) if operation.path else a.writable
        for path in required:
            if path not in a.writable or path not in b.writable:
                report(path, "field_not_writable")
            for model in (writer, reader):
                try:
                    ChangePolicy.bind_path(model, path)
                except KeyError:
                    report(path, "missing_field")
                    break
        return required

    for operation in operations:
        if writer.grain != reader.grain:
            report((), "grain")
        if operation.action == "order":
            if operation.path or not writer.ordered:
                report((), "order")
            continue
        if operation.action == "coverage":
            if operation.path:
                report(operation.path, "unexpected_path")
            if writer.coverage != "complete":
                report((), "coverage", writer.coverage == "unknown")
            continue
        if operation.action in ("append", "replace", "patch", "remove"):
            paths = change_paths()
            if operation.action in ("patch", "remove"):
                if writer.key != reader.key:
                    report((), "key", True)
                for path in paths:
                    fields(writer.fields, reader.fields, (), path)
                continue
            if not paths:
                continue
        if operation.action != "read" and not operation.path:
            report((), "field_required")
            continue
        if not operation.path:
            if reader.ordered and not writer.ordered:
                report((), "order")
            if reader.key and writer.key != reader.key:
                report((), "key", True)
            if reader.coverage == "complete" and writer.coverage != "complete":
                report((), "coverage", writer.coverage == "unknown")
        fields(writer.fields, reader.fields, (), operation.path or ())
    return differences


class Assessment(Spec):
    operation: Operation
    status: Literal["satisfied", "conditional", "conflict", "unknown"]
    differences: list[Difference]
    uninvolved: tuple[Path, ...]


def assess_contract(
    writer: DataDescriptor,
    reader: DataDescriptor,
    operations: tuple[Operation, ...],
    *,
    writer_changes: ChangePolicy | None = None,
    reader_changes: ChangePolicy | None = None,
) -> list[Assessment]:
    """定向比较。只有可在确定切面上补证的集合条件可交给采用步骤验证。"""
    paths = {
        path
        for model in (writer, reader)
        for name, node in model.fields.items()
        for path in leaf_paths(node.value, (name,))
    }
    results = []
    for operation in operations:
        differences = compare_contract(
            writer,
            reader,
            (operation,),
            writer_changes=writer_changes,
            reader_changes=reader_changes,
        )
        status = "satisfied"
        if any(d.status == "conflict" for d in differences):
            status = "conflict"
        elif differences:
            status = (
                "conditional"
                if all(d.reason in ("key", "coverage") for d in differences)
                else "unknown"
            )
        prefixes = (operation.path or (),)
        if operation.action in ("order", "coverage", "remove"):
            prefixes = ()
        elif operation.action == "patch" and not operation.path:
            prefixes = writer_changes.writable if writer_changes else ()
        unused = sorted(
            p
            for p in paths
            if not any(p[: len(prefix)] == prefix for prefix in prefixes)
        )
        results.append(
            Assessment(
                operation=operation,
                status=status,
                differences=differences,
                uninvolved=unused,
            )
        )
    return results
