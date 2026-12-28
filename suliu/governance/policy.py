"""按已核身份、目标及真实输入判定。局部位置只在确定提交或内容版内有效。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, StrictInt, model_validator

from ..model.changes import TimePoint
from ..model.descriptor import (
    ChangeAction,
    DataDescriptor,
    Name,
    Path,
    Spec,
    leaf_paths,
)
from ..model.relations import Combination
from ..model.targets import Mask
from ..model.validation import Predicate


class Target(Spec):
    """domain 不带 ref，其他目标用 ref 指明身份。只有 source 还必须指定 binding 版号。"""

    kind: Literal[
        "domain",
        "definition",
        "revision",
        "source",
        "submission",
        "dataset",
        "content",
        "asset",
        "product",
        "computation",
        "calculation",
        "result",
    ]
    ref: UUID | None = None
    binding: StrictInt | None = Field(None, gt=0, le=2**63 - 1)

    @model_validator(mode="after")
    def check_reference(self) -> Self:
        if (self.kind == "domain") != (self.ref is None) or (self.kind == "source") != (
            self.binding is not None
        ):
            raise ValueError("invalid target")
        return self


RELEASE_ACTIONS = {
    "prepare_release",
    "select_release",
    "verify_release",
    "withdraw_release",
}

ACTIONS = {
    "domain": {
        "register",
        "register_source",
        "manage_source_metadata",
        "trace",
        "export_lineage",
        "bind_delivery_destination",
        "withdraw",
        "dispose_representation",
        "verify_disposition",
        "register_dataset",
        "register_asset",
        "register_product",
        "issue_quality",
        "register_work",
        "inspect_work",
        "cancel_work",
        "manage_budget",
        "submit_feedback",
        "review_feedback",
        "subscribe",
        "review_change",
        "register_search_space",
        "search",
        "analyze",
        "explore",
        "adopt_finding",
        "register_computation",
        "evaluate",
        "retain",
    },
    "computation": {"revise_computation"},
    "calculation": {"describe_calculation", "call", "stop_calculation"},
    "result": {"verify_delivery", "export", "manage_result", "verify_result"},
    "definition": {"revise"},
    "revision": {
        "issue",
        "bind",
        "compare",
        "describe_revision",
        "retire",
        "combine",
        "use_mapping",
    },
    "source": {"submit", "submit_file", "rebind", "inspect_source_progress"},
    "submission": {
        "export",
        "list",
        "receipt",
        "verify_delivery",
        "process",
        "assess",
        "resolve_identity",
        "verify_identity",
    },
    "dataset": {
        "export",
        *RELEASE_ACTIONS,
        "query_supply",
        "adopt",
        "assess_quality",
        "approve_quality",
        "verify_quality",
        "manage_dataset",
        "register_virtual",
        "bind_asset",
        "list",
        "verify_delivery",
    },
    "asset": {
        "export",
        *RELEASE_ACTIONS,
        "query_supply",
        "verify_delivery",
        "manage_asset",
        "bind_asset",
    },
    "product": {
        *RELEASE_ACTIONS,
        "query_supply",
        "verify_delivery",
        "manage_product",
        "export",
    },
    "content": {"list", "verify_delivery", "export"},
}


class Processor(Spec):
    """由目标授权签发方限定。组织、域和用途始终沿用请求上下文。"""

    subject: Name
    actor: Name
    role: Name
    delegation: Name | None = None


class IdentityScope(Spec):
    """本端获准判断或查证的对端提交与身份定义范围。"""

    peer: UUID
    scope_key: Name


class CombinationScope(Spec):
    combination: Combination
    recipient: Name
    valid_from: TimePoint
    valid_until: TimePoint | None = None

    @model_validator(mode="after")
    def period(self) -> Self:
        if self.valid_until and self.valid_until <= self.valid_from:
            raise ValueError("invalid combination period")
        return self

    def covers(self, other: Self) -> bool:
        return (
            self.combination == other.combination
            and self.recipient == other.recipient
            and self.valid_from <= other.valid_from
            and (
                self.valid_until is None
                or other.valid_until is not None
                and other.valid_until <= self.valid_until
            )
        )


class SupplyPermit(Spec):
    """限于指定供应范围及公开解释版；不授予目录或底层读取权。"""

    scope_key: Name
    port: Name
    revision: UUID
    fields: frozenset[Path] = Field(min_length=1)


class Exclusive(Spec):
    """只在签发方指定的接收范围内，防止不同输出联合还原受限值。"""

    output: Name
    scope_key: Name
    alternative: Name


def _describe_actions(schema: dict) -> None:
    schema["items"]["enum"] = sorted(set.union(*ACTIONS.values()))
    schema["x-actions-by-target"] = {
        kind: sorted(names) for kind, names in ACTIONS.items()
    }


class Permissions(Spec):
    """同一目标的本次使用须由同一份许可覆盖。字段权限只授给 submission、dataset、content 或 result 的叶路径。

    project、expression、filters、internal 均须包含在 read 内。filters 还须可说明，internal 不能公开说明、投影或用于表达式。
    disclose 限于 project 或 expression，process 时限于 read 中的非内部字段。disclose、supply、masks、count 任一启用时必须指定 recipient，否则省略。
    """

    outputs: frozenset[Name] = frozenset()
    exclusive: frozenset[Exclusive] = frozenset()
    masks: frozenset[Mask] = frozenset()
    count: StrictBool = False
    supply: tuple[SupplyPermit, ...] = ()
    release_recipients: frozenset[Name] = frozenset()
    combinations: frozenset[CombinationScope] = Field(
        frozenset(),
        description="与 revision 的 combine 同时授予。两端均须覆盖实际组合、接收端和有效点。",
    )
    identity_scopes: frozenset[IdentityScope] = Field(
        frozenset(),
        description="与 submission 的 resolve_identity 或 verify_identity 同时授予。两端各指向对端提交。",
    )
    processor: Processor | None = Field(
        None,
        description="仅在 dataset 或 content 的读取许可，或正式供应许可中指定。来源提交另给实际处理者授予 process。",
    )
    actions: frozenset[Name] = Field(
        frozenset(),
        json_schema_extra=_describe_actions,
        description="按 target.kind 从 x-actions-by-target 选取。字段权限独立声明。",
    )
    trusted_keys: StrictBool = False
    describe: frozenset[Path] = frozenset()
    read: frozenset[Path] = frozenset()
    project: frozenset[Path] = frozenset()
    expression: frozenset[Path] = frozenset()
    disclose: frozenset[Path] = frozenset()
    recipient: Name | None = None
    # 客户端一次只可选一条已批准的条件。内部条件始终同时成立。
    filters: tuple[Predicate, ...] = ()
    internal: tuple[Predicate, ...] = ()
    positions: frozenset[StrictInt] | None = None
    max_members: StrictInt | None = Field(None, gt=0)
    allow_partial: StrictBool = False
    corrections: frozenset[ChangeAction] = Field(
        frozenset(),
        description="process 许可覆盖的变化动作，包含作为首版的 append 或 replace。",
    )
    include_in: frozenset[UUID] = Field(
        frozenset(),
        description="允许纳入的数据集。submission 的 process 必须同时具备 read 和非空 includeIn。质量核查另加 assess。",
    )
    combine_in: frozenset[UUID] = Field(
        frozenset(),
        description="includeIn 的子集。共同使用多个提交时，每个参与提交都须覆盖同一目标，包括修订时的基版来源。",
    )
    reference_until: AwareDatetime | None = Field(
        None, description="process 允许的引用留存上界，不得以许可有效期代替。"
    )
    copy_until: AwareDatetime | None = Field(
        None,
        description="允许在获准的数据集内独立保存本次范围的最晚时间，不授予读取权。",
    )

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        if (self.outputs or self.exclusive) and "call" not in self.actions:
            raise ValueError("calculation_call_required")
        if self.count and not self.read:
            raise ValueError("count_requires_readable_members")
        if len({(e.output, e.scope_key) for e in self.exclusive}) != len(
            self.exclusive
        ):
            raise ValueError("conflicting_disclosure_scope")
        if "submit_file" in self.actions and "submit" not in self.actions:
            raise ValueError("file intake requires submit")
        if bool(self.actions & RELEASE_ACTIONS) != bool(self.release_recipients):
            raise ValueError("explicit release recipients required")
        if ("query_supply" in self.actions) != bool(self.supply) or len(
            {(p.scope_key, p.port, p.revision) for p in self.supply}
        ) != len(self.supply):
            raise ValueError("explicit supply ports required")
        visible_filters = {c.path for c in self.filters}
        hidden = {c.path for c in self.internal}
        if not {m.path for m in self.masks} <= self.read - hidden:
            raise ValueError("mask_requires_readable_field")
        if "process" in self.actions:
            if (
                not self.read
                or not self.include_in
                or not self.combine_in <= self.include_in
            ):
                raise ValueError("processing scope required")
        elif (
            self.corrections
            or self.include_in
            or self.combine_in
            or self.reference_until
            or self.copy_until
            or "assess" in self.actions
        ):
            raise ValueError("processing permission required")
        if self.trusted_keys and "register_source" not in self.actions:
            raise ValueError("source registration required")
        if not (self.project | self.expression | visible_filters | hidden) <= self.read:
            raise ValueError("input not readable")
        if not visible_filters <= self.describe or hidden & (
            self.describe | self.project | self.expression
        ):
            raise ValueError("invalid predicate visibility")
        releasable = (
            self.read - hidden
            if "process" in self.actions
            else self.project | self.expression
        )
        if not self.disclose <= releasable or bool(
            self.disclose or self.supply or self.masks or self.count
        ) != bool(self.recipient):
            raise ValueError("invalid disclosure")
        if self.positions is not None and (
            not self.positions or min(self.positions) < 0
        ):
            raise ValueError("invalid positions")
        if ("combine" in self.actions) != bool(self.combinations):
            raise ValueError("combination scope required")
        if bool(self.actions & {"resolve_identity", "verify_identity"}) != bool(
            self.identity_scopes
        ):
            raise ValueError("identity scope required")
        if (
            not self.read
            and not self.supply
            and (
                self.allow_partial
                or self.max_members is not None
                or self.positions is not None
                and not self.identity_scopes
            )
        ):
            raise ValueError("missing read permission")
        if not (self.actions or self.describe or self.read):
            raise ValueError("empty grant")
        return self

    def narrows(self, old: "Permissions") -> bool:
        if (
            (self.read or self.identity_scopes)
            and old.positions is not None
            and (self.positions is None or not self.positions <= old.positions)
        ):
            return False
        if self.read or self.supply:
            if self.processor != old.processor:
                return False
            if {c.key for c in self.internal} != {c.key for c in old.internal}:
                return False
            if old.max_members is not None and (
                self.max_members is None or self.max_members > old.max_members
            ):
                return False
        return (
            self.actions <= old.actions
            and self.masks <= old.masks
            and (not self.count or old.count)
            and ("call" not in self.actions or self.exclusive >= old.exclusive)
            and (
                not old.outputs
                or "call" not in self.actions
                or bool(self.outputs and self.outputs <= old.outputs)
            )
            and all(
                any(
                    (p.scope_key, p.port, p.revision)
                    == (q.scope_key, q.port, q.revision)
                    and p.fields <= q.fields
                    for q in old.supply
                )
                for p in self.supply
            )
            and self.release_recipients <= old.release_recipients
            and all(
                any(prior.covers(term) for prior in old.combinations)
                for term in self.combinations
            )
            and self.identity_scopes <= old.identity_scopes
            and self.corrections <= old.corrections
            and self.include_in <= old.include_in
            and self.combine_in <= old.combine_in
            and (
                not self.reference_until
                or bool(
                    old.reference_until and self.reference_until <= old.reference_until
                )
            )
            and (
                not self.copy_until
                or bool(old.copy_until and self.copy_until <= old.copy_until)
            )
            and self.read <= old.read
            and self.describe <= old.describe
            and self.project <= old.project
            and self.expression <= old.expression
            and self.disclose <= old.disclose
            and (not self.recipient or self.recipient == old.recipient)
            and {c.key for c in self.filters} <= {c.key for c in old.filters}
            and (not self.trusted_keys or old.trusted_keys)
            and (not self.allow_partial or old.allow_partial)
        )


class Grant(Spec):
    subject: Name
    actor: Name
    delegation: Name | None = None
    role: Name
    purpose: Name
    target: Target
    permissions: Permissions
    valid_from: AwareDatetime
    valid_until: AwareDatetime

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        if self.valid_from >= self.valid_until or (
            self.actor != self.subject and not self.delegation
        ):
            raise ValueError("invalid term or delegation")
        p = self.permissions
        if not p.actions <= ACTIONS[self.target.kind]:
            raise ValueError("action outside target")
        if self.target.kind not in ("submission", "dataset", "content", "result") and (
            p.describe or p.read
        ):
            raise ValueError("fields require a data target")
        if p.processor:
            if not p.supply and (
                self.target.kind not in ("dataset", "content") or not p.read
            ):
                raise ValueError("managed read required")
            if p.processor.subject != p.processor.actor and not p.processor.delegation:
                raise ValueError("delegation required")
        if p.supply and p.positions:
            raise ValueError("positions require fixed content")
        if self.target.kind == "dataset" and p.positions:
            raise ValueError("positions require fixed content")
        return self


def validate_fields(p: Permissions, model: DataDescriptor, received: int) -> None:
    """只授予确定叶路径。不能用父对象通配未来新增的分支。"""
    if p.positions and max(p.positions) >= received:
        raise ValueError("position outside submission")
    for path in p.describe | p.read:
        node = model.field(path)
        if set(leaf_paths(node.value, path)) != {path}:
            raise ValueError("not a leaf")
    for condition in (*p.filters, *p.internal):
        condition.bind(model)
    for term in p.masks:
        value = model.field(term.path).value
        if (term.method == "redact" and value.type != "text") or (
            term.method == "round"
            and (value.type != "decimal" or term.scale >= value.scale)
        ):
            raise ValueError("invalid_mask")


@dataclass(frozen=True)
class Controls:
    """只有受控算子实际使用的路径参与本次授权和段内依据。"""

    masks: frozenset[Mask] = frozenset()
    conditions: tuple[Predicate, ...] = ()
    counted: bool = False

    @property
    def paths(self):
        return frozenset(m.path for m in self.masks) | {c.path for c in self.conditions}

    def within(self, paths, *, members=True):
        return Controls(
            frozenset(m for m in self.masks if m.path in paths),
            tuple(c for c in self.conditions if c.path in paths),
            self.counted and members,
        )


NO_CONTROLS = Controls()


@dataclass(frozen=True)
class Use:
    action: str
    target: Target
    fields: tuple[Path, ...] = ()
    predicate: Predicate | None = None
    recipient: str | None = None
    expressions: tuple[Path, ...] = ()
    trusted_keys: bool = False
    positions: tuple[int, ...] = ()
    identity_scope: IdentityScope | None = None
    other_target: Target | None = None
    binding_revision: int | None = None
    input_positions: tuple[int, ...] | range | None = None
    combine: bool = False
    assess: bool = False
    approve: bool = False
    correction: ChangeAction | None = None
    membership: Literal["remove", "replace"] | None = None
    qualifiers: tuple[Path, ...] = ()
    field_positions: dict[Path, frozenset[int]] | None = None
    content_positions: dict[UUID, set[int]] | None = None
    match_keys: tuple[Path, ...] = ()
    combination: Combination | None = None
    valid_at: TimePoint | None = None
    file: bool = False
    resume: bool = False
    controls: Controls = NO_CONTROLS

    @property
    def operands(self):
        return frozenset((*self.expressions, *self.match_keys)) | self.controls.paths


@dataclass(frozen=True)
class Decision:
    grant_id: UUID
    permissions: Permissions
    expires: datetime
    dependencies: frozenset[Path]
    # 本人按原用途领取时，原始授权仍在域上，禁令按这次结果本身核定。
    retained: bool = False

    def predicate_index(self, use: Use) -> int | None:
        """通过授权内的位置引用已核条件，不将参数写入审计。"""
        if use.predicate is None:
            return None
        return next(
            i
            for i, c in enumerate(self.permissions.filters)
            if c.accepts(use.predicate)
        )


def permits(p: Permissions, use: Use) -> bool:
    controlled = use.controls
    if controlled.counted and not p.count:
        return False
    if not controlled.masks <= p.masks:
        return False
    if any(
        not any(c.accepts(requested) for c in p.filters)
        for requested in controlled.conditions
    ):
        return False
    if use.action == "query_supply":
        return bool(p.supply and use.recipient == p.recipient)
    if use.action in RELEASE_ACTIONS:
        return use.action in p.actions and use.recipient in p.release_recipients
    if use.action == "combine":
        return any(
            term.combination == use.combination
            and term.recipient == use.recipient
            and term.valid_from <= use.valid_at
            and (term.valid_until is None or use.valid_at < term.valid_until)
            for term in p.combinations
        )
    if not p.read.issuperset(use.match_keys):
        return False
    if use.action in ("resolve_identity", "verify_identity"):
        return (
            use.action in p.actions
            and use.identity_scope in p.identity_scopes
            and (p.positions is None or p.positions.issuperset(use.positions))
        )
    if use.action == "process":
        target = use.other_target
        return bool(
            target
            and target.kind == "dataset"
            and target.ref in (p.combine_in if use.combine else p.include_in)
            and (p.max_members is None or len(use.positions) <= p.max_members)
            and (not use.correction or use.correction in p.corrections)
            and (not use.membership or not p.internal)
            and (use.membership != "replace" or p.positions is None)
            and (not use.assess or "assess" in p.actions)
            and p.read.issuperset((*use.fields, *use.expressions, *use.qualifiers))
            and (
                use.predicate is None
                or any(c.accepts(use.predicate) for c in p.filters)
            )
            and (
                use.recipient is None
                or (
                    p.recipient == use.recipient
                    and p.disclose.issuperset((*use.fields, *use.expressions))
                )
            )
            and (p.positions is None or p.positions.issuperset(use.positions))
        )
    if use.action in ACTIONS[use.target.kind]:
        return (
            use.action in p.actions
            and (not use.file or "submit_file" in p.actions)
            and (not use.approve or "approve_quality" in p.actions)
            and (not use.trusted_keys or p.trusted_keys)
        )
    if use.target.kind not in (
        "submission",
        "dataset",
        "content",
        "product",
        "asset",
        "result",
    ):
        return False
    if use.action == "describe":
        return bool(p.describe) and p.describe.issuperset(use.fields)
    if use.action not in {"read", "project", "expression", "filter", "disclose"}:
        return False
    if not p.read or (
        p.positions is not None and not p.positions.issuperset(use.positions)
    ):
        return False
    if use.predicate is not None and not any(
        c.accepts(use.predicate) for c in p.filters
    ):
        return False
    if use.action == "filter":
        return use.predicate is not None and not use.fields and not use.expressions
    if use.action == "read":
        return p.read.issuperset(use.fields) and not use.expressions
    if use.action == "expression":
        return (
            bool(use.fields)
            and p.expression.issuperset(use.fields)
            and not use.expressions
        )
    # 始终以原输入字段判定，别名不参与权限判断。
    if not p.project.issuperset(use.fields) or not p.expression.issuperset(
        use.expressions
    ):
        return False
    if not (
        use.fields
        or use.expressions
        or controlled.counted
        or controlled.masks
        or use.match_keys
    ):
        return False
    if use.action == "disclose" or use.recipient is not None:
        return (
            bool(p.recipient)
            and p.recipient == use.recipient
            and p.disclose.issuperset((*use.fields, *use.expressions))
        )
    return True
