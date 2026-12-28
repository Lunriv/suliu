"""M01 仅解释显式指定的映射版。身份确认、组合权和实际求值由各自用例核定。"""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime

from .comparison import Operation, compare_contract
from .descriptor import (
    Array,
    DataDescriptor,
    DecimalType,
    Instant,
    MappingBody,
    MappingEnd,
    Name,
    Numeric,
    Path,
    Record,
    Relation,
    ServicePort,
    Spec,
)
from .registry import ResolvedModel


class MappingRequest(Spec):
    revisions: tuple[UUID, ...]
    writer_domain: Name
    reader_domain: Name
    writer_role: Name
    reader_role: Name
    target_grain: Name
    valid_at: AwareDatetime
    scope_key: Name | None = None


class Measure(Spec):
    dimension: Name | None = None
    unit: Name | None = None
    precision: int | None = None
    scale: int | None = None


def _measure(value):
    if isinstance(value, Instant):
        return Measure(precision=value.precision)
    if isinstance(value, Numeric):
        return Measure(
            dimension=value.dimension,
            unit=value.unit,
            precision=value.precision if isinstance(value, DecimalType) else None,
            scale=value.scale if isinstance(value, DecimalType) else None,
        )


class MappedField(Spec):
    operation: Operation
    target: Path
    relation: Relation
    writer_measure: Measure | None = None
    reader_measure: Measure | None = None
    conversion_rule: Name | None = None
    rounding: Name | None = None
    time_basis: Name | None = None
    conflicts: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


class MappingResolution(Spec):
    """resolved 仅表示存在唯一可解释的对应。要求项未核实前不承诺组合、贡献或执行。"""

    status: Literal["resolved", "ambiguous", "conflict", "unknown"]
    reasons: tuple[str, ...] = ()
    revision: UUID | None = None
    direction: Literal["forward", "reverse"] | None = None
    writer: MappingEnd | None = None
    reader: MappingEnd | None = None
    fields: tuple[MappedField, ...] = ()
    requirements: tuple[str, ...] = ()


def _endpoint(model, role):
    return model.domain.key, model.contract_revision or model.revision, role


def _match(body, request, writer, reader, purpose):
    endpoints = tuple(
        (e.domain, e.revision, e.role) for e in (body.source, body.target)
    )
    actual = (
        _endpoint(writer, request.writer_role),
        _endpoint(reader, request.reader_role),
    )
    if endpoints == actual:
        reverse = False
    elif endpoints[::-1] == actual:
        if body.direction != "both":
            return None, "direction"
        reverse = True
    else:
        return None, "endpoint"
    if request.target_grain != reader.descriptor.grain:
        return None, "grain"
    if request.scope_key != body.scope_key:
        return None, "scope"
    if purpose not in body.purposes:
        return None, "purpose"
    if request.valid_at < body.valid_from or (
        body.valid_until and request.valid_at >= body.valid_until
    ):
        return None, "validity"
    return reverse, None


def _project(model, path):
    """将已对应的两条局部路径放在同一比较位置。可缺父项不能生成必填子项。"""
    node = model.field(path)
    required = node.required
    for n in range(1, len(path)):
        parent = model.field(path[:n])
        if isinstance(parent.value, Array):
            return None
        required = required and parent.required and not parent.nullable
    return DataDescriptor(
        grain=model.grain,
        ordered=False,
        fields={"value": node.model_copy(update={"required": required})},
    )


def _compare_field(writer, reader, op, link, reverse, source, target_end):
    target = link.source if reverse else link.target
    left = _project(writer, op.path)
    right = _project(reader, target)
    conflicts = []
    missing = []
    conversion = link.conversion
    if link.relation == "reference" and op.action != "equality":
        conflicts.append("reference_only")
    if link.relation == "contained_by" and op.action not in ("read", "equality"):
        conflicts.append("not_equivalent")
    a, b = writer.field(op.path).value, reader.field(target).value
    if conversion:
        if isinstance(a, (Record, Array)):
            conflicts.append("scalar_conversion_required")
        if isinstance(a, Instant) and not conversion.time_basis:
            missing.append("time_basis")
    if not left or not right:
        missing.append("collection_grain")
    else:
        if op.action == "equality":
            for model, end in ((left, source), (right, target_end)):
                field = model.fields["value"]
                if not field.required and not end.missing:
                    missing.append("missing_policy")
                if field.nullable and not end.nulls:
                    missing.append("null_policy")
        # 粒度另按两端关系核定。字段值域、空缺、尺度、字典和可加性沿用 03.1。
        for diff in compare_contract(
            left, right, (Operation(action=op.action, path=("value",)),)
        ):
            if diff.reason == "grain":
                continue
            if (
                diff.reason == "meaning"
                and link.relation != "equivalent"
                and diff.path == ("value",)
            ):
                continue
            if (
                conversion
                and diff.path == ("value",)
                and diff.reason
                in ("unit", "decimal_precision", "integer_range", "instant_precision")
                and diff.status != "unknown"
            ):
                continue
            (conflicts if diff.status == "conflict" else missing).append(diff.reason)
    return MappedField(
        operation=op,
        target=target,
        relation=link.relation,
        writer_measure=_measure(a),
        reader_measure=_measure(b),
        conversion_rule=(conversion.inverse_rule if reverse else conversion.rule)
        if conversion
        else None,
        rounding=conversion.rounding if conversion else None,
        time_basis=conversion.time_basis if conversion else None,
        conflicts=tuple(dict.fromkeys(conflicts)),
        missing=tuple(dict.fromkeys(missing)),
    )


def resolve_mapping(
    writer: ResolvedModel,
    reader: ResolvedModel,
    request: MappingRequest,
    operations: tuple[Operation, ...],
    purpose: str,
    candidates: dict[UUID, MappingBody],
) -> MappingResolution:
    """仅在同一请求的确定、已签且获准的候选集中选择，不按最新版或比较结果择优。"""
    if not operations or any(
        op.action not in ("read", "equality", "range", "add") or not op.path
        for op in operations
    ):
        return MappingResolution(
            status="unknown", reasons=("field_operation_required",)
        )
    applicable = []
    excluded = set()
    for ref, body in candidates.items():
        reverse, reason = _match(body, request, writer, reader, purpose)
        if reason:
            excluded.add(reason)
            continue
        links = {f.target if reverse else f.source: f for f in body.fields}
        if any(op.path not in links for op in operations):
            excluded.add("unmapped_field")
            continue
        applicable.append((ref, body, reverse, links))
    if not applicable:
        return MappingResolution(
            status="unknown"
            if not excluded or "unmapped_field" in excluded
            else "conflict",
            reasons=tuple(sorted(excluded)) or ("mapping_required",),
        )
    if len(applicable) > 1:
        return MappingResolution(status="ambiguous", reasons=("multiple_mappings",))
    ref, body, reverse, links = applicable[0]
    source, target = (
        (body.target, body.source) if reverse else (body.source, body.target)
    )
    fields = tuple(
        _compare_field(
            writer.descriptor,
            reader.descriptor,
            op,
            links[op.path],
            reverse,
            source,
            target,
        )
        for op in operations
    )
    requirements = []
    if any(e.matches.proof == "declared" for e in (source, target)):
        requirements.append("cardinality_check")
    if "entity" in (source.identity, target.identity):
        requirements.append("identity_link")
    if "source_object" in (source.identity, target.identity):
        requirements.append("source_identity")
    if source.grain != target.grain:
        requirements.append("grain_alignment")
    if any(f.conversion_rule for f in fields):
        requirements.append("conversion_check")
    if any(op.action == "add" for op in operations) and (
        source.grain != target.grain
        or any(
            e.matches.proof != "contract"
            or e.matches.maximum != 1
            or e.matches.minimum != 1
            for e in (source, target)
        )
    ):
        requirements.append("contribution_rule")
    status = "resolved"
    if any(f.conflicts for f in fields):
        status = "conflict"
    elif any(f.missing for f in fields):
        status = "unknown"
    return MappingResolution(
        status=status,
        revision=ref,
        direction="reverse" if reverse else "forward",
        writer=source,
        reader=target,
        fields=fields,
        requirements=tuple(requirements),
    )


def covers_projection(body: MappingBody, purpose, start, *, key=None, until=None):
    """绑定时只知承诺期限，发布时才确定供应范围。实际取用核当前时点。"""
    return (
        purpose in body.purposes
        and (key is None or body.scope_key is None or body.scope_key == key)
        and body.valid_from <= start
        and (
            body.valid_until is None
            or start < body.valid_until
            and until is not None
            and until <= body.valid_until
        )
    )


def projection_source(body: MappingBody, models, domain: str, port: ServicePort):
    route = projection_paths(body, models, domain, port)
    return route[0] if route else None


def projection_paths(body: MappingBody, models, domain: str, port: ServicePort):
    """由已签映射反查公开端口的输入。只接受可按读方向无损解释的同粒度同义字段。"""
    left, right = body.source, body.target
    writer, reader = models
    reverse = (right.domain, right.revision) != (domain, port.model_revision)
    if reverse:
        if body.direction != "both":
            return None
        left, right = right, left
        writer, reader = reader, writer
    if (right.domain, right.revision) != (
        domain,
        port.model_revision,
    ) or left.grain != right.grain:
        return None
    links = {f.source if reverse else f.target: f for f in body.fields}
    for path in port.fields:
        link = links.get(path)
        if not link or link.relation != "equivalent":
            return None
        op = Operation(action="read", path=link.target if reverse else link.source)
        diff = _compare_field(
            writer.descriptor, reader.descriptor, op, link, reverse, left, right
        )
        if diff.conflicts or diff.missing:
            return None
    return writer, {
        p: links[p].target if reverse else links[p].source for p in port.fields
    }
