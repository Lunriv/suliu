"""把已授权的描述转换为目录条目、搜索命中依据和可分页的字段说明。"""

from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from ..model.descriptor import Array, DataDescriptor, FieldSpec, Path, Record


class Relation(BaseModel):
    revision: UUID
    role: str
    side: Literal["source", "target"]
    direction: Literal["forward", "both"]
    relation: str
    scopeKey: str | None = None


class Container(BaseModel):
    type: Literal["array", "object"]
    itemNullable: bool | None = None
    label: str | None = None
    meaning: str | None = None
    required: bool | None = None
    nullable: bool | None = None


class Column(BaseModel):
    path: Path
    field: FieldSpec
    containers: tuple[Container, ...]
    relations: list[Relation]


class Match(BaseModel):
    attribute: str
    value: str
    path: Path | None = None


class Hit(BaseModel):
    target: dict[str, str | UUID]
    fieldsAvailable: bool
    revision: UUID | None = None
    label: str | None = None
    description: dict[str, str | UUID | bool]
    matches: list[Match]
    selection: UUID | None = None
    port: str | None = None
    role: str | None = None
    ordinal: int | None = None


@dataclass
class Entry:
    kind: str
    ref: UUID
    descriptor: DataDescriptor | None
    anchors: tuple
    revision: UUID | None = None
    label: str | None = None
    scope_key: str | None = None
    dataset: UUID | None = None
    slot: dict | None = None
    relations: dict[Path, list[Relation]] = field(default_factory=dict)

    def hit(self, matches):
        target = {"kind": self.kind, "ref": self.ref}
        if self.dataset:
            target["dataset"] = self.dataset
        if self.scope_key:
            target["scopeKey"] = self.scope_key
        description = {"operationId": "getCapabilities", **target}
        description["target"] = description.pop("ref")
        slot = {}
        if self.slot:
            description["supply"] = True
            slot = self.slot
        else:
            description["revision"] = self.revision
        return Hit(
            target=target,
            description=description,
            revision=self.revision,
            fieldsAvailable=bool(self.descriptor and self.descriptor.fields),
            label=self.label,
            matches=matches,
            **slot,
        )

    def columns(self):
        def walk(node, path, containers):
            value = node.value
            envelope = {
                "label": node.label,
                "meaning": node.meaning,
                "required": node.required,
                "nullable": node.nullable,
            }
            while isinstance(value, Array):
                containers += (
                    Container(
                        type="array", itemNullable=value.item_nullable, **envelope
                    ),
                )
                envelope = {}
                value = value.items
            if isinstance(value, Record) and value.fields:
                child_containers = (*containers, Container(type="object", **envelope))
                for name, child in sorted(value.fields.items()):
                    yield from walk(child, (*path, name), child_containers)
            else:
                yield Column(
                    path=path,
                    field=node,
                    containers=containers,
                    relations=self.relations.get(path, []),
                )

        if self.descriptor:
            for name, node in sorted(self.descriptor.fields.items()):
                yield from walk(node, (name,), ())


def _keyword(q, attributes, path=None):
    token = q.casefold()
    partial = None
    for name, value in attributes:
        if not value:
            continue
        folded = value.casefold()
        if token == folded:
            return 0, Match(attribute=name, value=value, path=path)
        if partial is None and token in folded:
            partial = (1, Match(attribute=name, value=value, path=path))
    return partial


def _column(column, params):
    node = column.field
    value = node.value
    while isinstance(value, Array):
        value = value.items
    if params.path and tuple(params.path) != column.path:
        return None
    if params.mapping and not any(
        r.revision == params.mapping for r in column.relations
    ):
        return None
    unit, dimension = getattr(value, "unit", None), getattr(value, "dimension", None)
    if (
        params.unit
        and params.unit != unit
        or params.dimension
        and params.dimension != dimension
    ):
        return None
    if (
        params.fieldType
        and params.fieldType != value.type
        and not any(c.type == params.fieldType for c in column.containers)
    ):
        return None
    if params.meaning and (
        not node.meaning or params.meaning.casefold() not in node.meaning.casefold()
    ):
        return None
    if params.q:
        return _keyword(
            params.q,
            [
                ("name", column.path[-1]),
                ("label", node.label),
                ("meaning", node.meaning),
                *(("parent", key) for key in column.path[:-1]),
                *(("parentLabel", c.label) for c in column.containers),
                *(("parentMeaning", c.meaning) for c in column.containers),
            ],
            column.path,
        )
    for attribute, actual in (
        ("meaning", node.meaning),
        ("unit", unit),
        ("dimension", dimension),
        ("fieldType", params.fieldType),
        ("mapping", params.mapping),
    ):
        if getattr(params, attribute):
            return 0, Match(attribute=attribute, value=str(actual), path=column.path)
    return 0, Match(attribute="field", value=column.path[-1], path=column.path)


def fields(entry, params):
    results = []
    for column in entry.columns():
        if match := _column(column, params):
            results.append((match[0], column))
    return [item for _, item in sorted(results, key=lambda x: (x[0], x[1].path))]


def search(entries, params):
    filtered = any(
        (
            params.path,
            params.mapping,
            params.fieldType,
            params.meaning,
            params.unit,
            params.dimension,
        )
    )
    results = []
    for entry in entries:
        best = None
        if not filtered and params.q and entry.label:
            best = _keyword(params.q, [("label", entry.label)])
        if filtered or params.q:
            for column in entry.columns():
                match = _column(column, params)
                if match and (best is None or match[0] < best[0]):
                    best = match
                if best and best[0] == 0:
                    break
            if not best:
                continue
        hit = entry.hit([best[1]] if best else [])
        key = (
            best[0] if best else 0,
            entry.kind,
            entry.ref,
            entry.scope_key or "",
            hit.port or "",
            hit.role or "",
            hit.ordinal or 0,
        )
        results.append((key, hit, entry.anchors))
    results.sort(key=lambda x: x[0])
    return [item for _, item, _ in results], [anchors for _, _, anchors in results]
