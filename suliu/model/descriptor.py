"""模型的局部名字就是字段键。显示名称只参与展示。"""

import re
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

Name = Annotated[str, Field(min_length=1, pattern=r"^[^\x00]+$")]
Path = Annotated[tuple[Name, ...], Field(min_length=1)]


class Spec(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, alias_generator=to_camel, populate_by_name=True
    )


class Scalar(Spec):
    type: Literal["boolean", "text", "date"]


class Numeric(Spec):
    dimension: Name | None = None
    unit: Name | None = None


def integer_value(raw: object) -> int:
    if isinstance(raw, str) and re.fullmatch(r"-?(0|[1-9][0-9]*)", raw):
        try:
            return int(raw)
        except ValueError:
            raise ValueError("integer_range") from None
    if type(raw) is not int:
        raise ValueError("integer")
    return raw


class Integer(Numeric):
    type: Literal["integer"]
    minimum: StrictInt
    maximum: StrictInt

    _bounds = field_validator(
        "minimum", "maximum", mode="before", json_schema_input_type=int | str
    )(integer_value)

    @field_serializer("minimum", "maximum", when_used="json")
    def encode_bound(self, value: int) -> str:
        return str(value)

    @model_validator(mode="after")
    def valid_bounds(self) -> Self:
        if self.minimum > self.maximum:
            raise ValueError("minimum exceeds maximum")
        return self


class DecimalType(Numeric):
    type: Literal["decimal"]
    additive: StrictBool | None = None
    precision: Annotated[StrictInt, Field(gt=0)]
    scale: Annotated[StrictInt, Field(ge=0)]

    @model_validator(mode="after")
    def valid_scale(self) -> Self:
        if self.scale > self.precision:
            raise ValueError("scale exceeds precision")
        return self


class Instant(Spec):
    type: Literal["instant"]
    precision: Annotated[StrictInt, Field(ge=0, le=6)]


class Enumeration(Spec):
    type: Literal["enum"]
    vocabulary: Name
    values: Annotated[tuple[str, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_values(self) -> Self:
        if len(set(self.values)) != len(self.values):
            raise ValueError("repeated enum value")
        return self


class Record(Spec):
    type: Literal["object"]
    fields: dict[Name, "FieldSpec"]


class Array(Spec):
    type: Literal["array"]
    items: "Value"
    item_nullable: StrictBool = False


Value = Annotated[
    Scalar | Integer | DecimalType | Instant | Enumeration | Record | Array,
    Field(discriminator="type"),
]


class FieldSpec(Spec):
    value: Value
    label: Name | None = None
    meaning: Name | None = None
    required: StrictBool = True
    nullable: StrictBool = False


FieldSpec.model_rebuild()


def leaf_paths(value: Value, path: Path):
    while isinstance(value, Array):
        value = value.items
    if isinstance(value, Record) and value.fields:
        for key, node in value.fields.items():
            yield from leaf_paths(node.value, (*path, key))
    else:
        yield path


class DataDescriptor(Spec):
    fields: dict[Name, FieldSpec]
    grain: Name
    ordered: StrictBool
    # 有限批内保留每次出现。只有声明了候选键才检查唯一性。
    key: tuple[Path, ...] = ()
    coverage: Literal["unknown", "partial", "complete"] = "unknown"

    def field(self, path: Path) -> FieldSpec:
        node = self.fields[path[0]]
        for part in path[1:]:
            value = node.value
            while isinstance(value, Array):
                value = value.items
            if not isinstance(value, Record):
                raise KeyError(path)
            node = value.fields[part]
        return node

    @model_validator(mode="after")
    def valid_key(self) -> Self:
        if len(self.key) != len(set(self.key)):
            raise ValueError("duplicate key path")
        for path in self.key:
            fields = self.fields
            for part in path:
                node = fields.get(part)
                if node is None or node.nullable or not node.required:
                    raise ValueError(
                        f"key requires a present, non-null field at {path}"
                    )
                fields = node.value.fields if isinstance(node.value, Record) else {}
            if node.value.type in ("object", "array"):
                raise ValueError(f"unsupported compound key value at {path}")
        return self


class ModelBody(Spec):
    kind: Literal["model"]
    descriptor: DataDescriptor


ChangeAction = Literal["append", "replace", "patch", "remove"]


class ChangePolicy(Spec):
    """允许 replace 时必须且仅此时设 authoritative。允许 patch 时必须且仅此时列出 writable 路径。

    source_key 以来源、代次和源键跨版识别。occurrence 以基版中的位置定位，不能用作跨来源身份。
    """

    actions: frozenset[ChangeAction] = Field(min_length=1)
    identity: Literal["source_key", "occurrence"]
    writable: tuple[Path, ...] = ()
    authoritative: StrictBool = False
    atomic: StrictBool = False
    intent_scope: Literal["source", "generation"] = "source"

    @model_validator(mode="after")
    def check_actions(self) -> Self:
        if ("patch" in self.actions) != bool(self.writable):
            raise ValueError("patch requires writable paths")
        if ("replace" in self.actions) != self.authoritative:
            raise ValueError("replacement requires authority")
        return self

    def bind(self, descriptor: DataDescriptor):
        for path in self.writable:
            self.bind_path(descriptor, path)

    @staticmethod
    def bind_path(descriptor: DataDescriptor, path: Path):
        # 只有对象可以逐层寻址，数组始终整体赋值。
        fields = descriptor.fields
        for name in path:
            node = fields[name]
            fields = node.value.fields if isinstance(node.value, Record) else {}


class ContractBody(Spec):
    kind: Literal["source_contract"]
    format: Literal["json"]
    model_revision: UUID
    changes: ChangePolicy | None = None


class Cardinality(Spec):
    """每个本端成员在另一端的匹配数。maximum=null 明确表示无上限。"""

    minimum: StrictInt = Field(ge=0)
    maximum: StrictInt | None = Field(ge=1)
    proof: Literal["declared", "contract"] = Field(
        "declared",
        description="contract 代表本映射签发方的契约保证，不代表核过实际成员。",
    )

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("invalid cardinality")
        return self


class MappingEnd(Spec):
    domain: Name
    revision: UUID
    role: Name
    grain: Name
    identity: Literal["occurrence", "source_object", "entity"]
    matches: Cardinality
    unmatched: Literal["keep", "exclude", "reject"]
    missing: Literal["unmatched", "reject"] | None = None
    nulls: Literal["unmatched", "reject"] | None = None


class Conversion(Spec):
    """固定外部转换规范，M01 不执行转换。"""

    rule: Name
    rounding: Name
    time_basis: Name | None = None
    inverse_rule: Name | None = None


type Relation = Literal["equivalent", "contained_by", "reference", "conversion"]


class Correspondence(Spec):
    source: Path
    target: Path
    relation: Relation
    conversion: Conversion | None = None

    @model_validator(mode="after")
    def conversion_spec(self) -> Self:
        if (self.relation == "conversion") != (self.conversion is not None):
            raise ValueError("conversion specification required only for conversion")
        return self


class MappingBody(Spec):
    kind: Literal["mapping"]
    source: MappingEnd
    target: MappingEnd
    direction: Literal["forward", "both"]
    fields: tuple[Correspondence, ...] = Field(min_length=1)
    purposes: tuple[Name, ...] = Field(min_length=1)
    scope_key: Name | None = None
    valid_from: AwareDatetime
    valid_until: AwareDatetime | None = None

    @model_validator(mode="after")
    def scope_and_roles(self) -> Self:
        if self.valid_until and self.valid_until <= self.valid_from:
            raise ValueError("empty validity interval")
        if self.source.role == self.target.role:
            raise ValueError("distinct endpoint roles required")
        if len({f.source for f in self.fields}) != len(self.fields) or len(
            {f.target for f in self.fields}
        ) != len(self.fields):
            raise ValueError("ambiguous field correspondence")
        if self.direction == "both" and any(
            f.relation == "contained_by"
            or (f.conversion and not f.conversion.inverse_rule)
            for f in self.fields
        ):
            raise ValueError("reverse correspondence not specified")
        return self


class Port(Spec):
    port: Name
    role: Name
    ordinal: StrictInt = Field(ge=0, le=2**63 - 1)


def distinct_ports(ports):
    if len({p.port for p in ports}) != len(ports) or len(
        {(p.role, p.ordinal) for p in ports}
    ) != len(ports):
        raise ValueError("duplicate port or input occurrence")


class ServicePort(Port):
    """只声明公开模型上的叶路径。实际组成和接收资格分别由产品和授权决定。"""

    model_revision: UUID
    fields: tuple[Path, ...] = Field(min_length=1)


class ServiceContract(Spec):
    kind: Literal["service_contract"]
    ports: tuple[ServicePort, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_ports(self) -> Self:
        distinct_ports(self.ports)
        return self

    @property
    def models(self):
        return tuple(dict.fromkeys(p.model_revision for p in self.ports))


Body = Annotated[
    ModelBody | ContractBody | MappingBody | ServiceContract,
    Field(discriminator="kind"),
]


class Draft(Spec):
    label: Name
    structure_version: Name
    semantic_version: Name
    body: Body
