"""M06 根据已证依赖判断影响。只说明指定方向的兼容性，不授权迁移。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, StrictInt

from ..model.comparison import (
    Assessment,
    Difference,
    Operation,
    compare_contract,
    predicate_operation,
)
from ..model.descriptor import ChangePolicy, Name, Spec
from ..model.registry import ResolvedModel
from .impact import dependencies


class ImpactRequest(Spec):
    """baseline 指定反查哪一端的已签历史。writer 核旧数据交新读方，reader 核原消费者接新写方。"""

    baseline: Literal["writer", "reader"]
    limit: StrictInt = Field(default=10, ge=1, le=100)
    after: Name | None = None


class ImpactItem(Spec):
    kind: Literal[
        "contract",
        "binding",
        "submission",
        "dataset",
        "content",
        "delivery",
        "release",
        "calculation",
        "virtual",
        "production",
    ]
    ref: UUID
    via: tuple[UUID, ...]
    compared_models: tuple[UUID, ...]
    binding: int | None = None
    current: bool | None = None
    selection: UUID | None = None
    scope_key: str | None = None
    requirement: UUID | None = None
    confirmed: bool | None = None
    pending_transmission: bool | None = None
    outputs: tuple[str, ...] = ()
    result: UUID | None = None
    adopted_result: UUID | None = None
    content: UUID | None = None
    dynamic: bool | None = None
    operations: tuple[Operation, ...]
    differences: list[Difference]
    status: Literal["affected", "excluded", "unknown"]
    action: Literal[
        "review_binding",
        "review_input",
        "review_requirement",
        "review_content",
        "review_query",
        "review_release",
        "review_calculation",
        "review_virtual",
        "review_production",
        "keep_interpretation",
        "verify_evidence",
    ]


class ImpactPage(Spec):
    baseline: UUID
    direction: Literal["writer", "reader"]
    declared: list[Assessment]
    cutoff: datetime
    items: list[ImpactItem]
    external: Literal["unknown"] = "unknown"
    truncated: bool = False
    next_after: str | None = None

    def fit(self, rows, budget):
        # 展示边界不参与影响判断。单项已超限仍由统一响应边界拒绝。
        size = len(self.items)
        while size:
            page = self.model_copy(
                update={
                    "items": self.items[:size],
                    "truncated": size < len(rows),
                    "next_after": rows[size - 1]["cursor"]
                    if size < len(rows)
                    else None,
                }
            )
            if size == 1 or len(page.model_dump_json(by_alias=True).encode()) <= budget:
                return page
            size //= 2
        return self


def _query(facts):
    for part in facts["parts"]:
        if "projection" in part:
            # 映射前的条件只属于来源读方，公开模型只承担实际返回的投影及集合承诺。
            for path in part["projection"]:
                yield Operation(path=path)
            if part["ordered"]:
                yield Operation(action="order")
            yield Operation(action="coverage")
            continue
        plan = part.get("plan") or facts.get("plan")
        if part.get("processing") or plan and plan.get("processing"):
            # 加工交接只按端内实际实参判断。不能将输出的局部名字当成输入字段。
            paths = part["dependencies"]
            for path in paths:
                yield Operation(path=path)
            for condition in part.get("internal", ()):
                if condition["path"] in paths:
                    yield predicate_operation(condition["path"], condition["op"])
            continue
        projected = {out["key"]: out["path"] for out in plan["outputs"]}
        for field in dependencies(
            part
            | {"query_basis": plan, "origins": part.get("origins") or facts["origins"]},
            None,
        ):
            path = field["path"]
            for reason in field["reasons"]:
                match reason["operation"]:
                    case "projection":
                        yield Operation(path=projected[reason["output"]])
                    case "expression":
                        yield Operation(action="add", path=path)
                    case "distinct":
                        yield Operation(action="equality", path=path)
                    case "filter" | "internal_filter":
                        yield predicate_operation(path, reason["op"])
        if part.get("ordered") or facts["ordered"]:
            yield Operation(action="order")
        if plan["require_complete"]:
            yield Operation(action="coverage")


def _requirements(kind, facts, policy):
    if kind in ("calculation", "virtual"):
        for operation in facts["operations"]:
            yield Operation.model_validate(operation)
        if facts.get("parts"):
            yield from _query(facts)
    elif kind in ("delivery", "production"):
        yield from _query(facts)
    elif kind == "release" and facts["fields"]:
        for path in facts["fields"]:
            yield Operation(action="read", path=path)
    elif kind == "submission" and facts["action"]:
        if facts["action"] == "patch":
            for path in facts["paths"] or ():
                yield Operation(action="patch", path=path)
        else:
            yield Operation(action=facts["action"])
    else:
        yield Operation()
        if kind in ("contract", "binding") and policy:
            for action in sorted(policy.actions):
                yield Operation(action=action)
        if kind == "dataset":
            for condition in facts["conditions"]:
                yield predicate_operation(condition["path"], condition["op"])


@dataclass(frozen=True)
class Consumer:
    kind: str
    ref: UUID
    facts: dict

    def counterparts(self, baseline):
        """在被替换端的对侧取实际修订，避免用最近一版代替历史窗口。"""
        if self.kind == "content":
            return (
                set(self.facts["writers"] or ())
                if baseline == "writer"
                else {self.facts["reader"]}
            )
        if baseline == "reader" and self.kind in ("delivery", "production", "virtual"):
            return {
                part["reader"] for part in self.facts["parts"] if part.get("reader")
            }
        return set()


def assess_use(
    use: Consumer, writer: ResolvedModel, reader: ResolvedModel, baseline, models
):
    f = use.facts
    kind = use.kind
    policy = ChangePolicy.model_validate(f["policy"]) if f.get("policy") else None
    operations = tuple(dict.fromkeys(_requirements(kind, f, policy)))
    # 模型演进时沿用实际绑定的操作声明。直接换契约时分别核对两份声明。
    left = writer.changes if writer.contract_revision else policy
    right = reader.changes if reader.contract_revision else policy
    original = writer if baseline == "writer" else reader
    refs = sorted(use.counterparts(baseline) or {str(original.revision)})
    issues = []
    for ref in refs:
        a, b = (
            (models[ref], reader.descriptor)
            if baseline == "writer"
            else (writer.descriptor, models[ref])
        )
        issues.extend(
            compare_contract(
                a, b, operations, writer_changes=left, reader_changes=right
            )
        )
    differences = list(dict.fromkeys(issues))
    if kind in ("binding", "submission") and not policy and (left or right):
        differences.append(
            Difference(
                operation=Operation(),
                path=(),
                reason="change_declaration_required",
                status="conflict",
            )
        )
    for reason in f.get("pending", {}):
        differences.append(
            Difference(
                operation=Operation(action=f["action"]),
                path=(),
                reason=reason,
                status="unknown",
            )
        )
    if f.get("invalid") or not operations:
        differences.append(
            Difference(
                operation=Operation(),
                path=(),
                reason="unresolved_input",
                status="unknown",
            )
        )
    if kind == "delivery" and (not f["confirmed"] or f["pendingTransmission"]):
        differences.append(
            Difference(
                operation=Operation(),
                path=(),
                reason="transmission_unconfirmed",
                status="unknown",
            )
        )
    if any(d.status == "conflict" for d in differences):
        status = "affected"
        action = {
            "contract": "review_binding",
            "binding": "review_binding",
            "submission": "review_input",
            "dataset": "review_requirement",
            "content": "review_content",
            "delivery": "review_query",
            "release": "review_release",
            "calculation": "review_calculation",
            "virtual": "review_virtual",
            "production": "review_production",
        }[kind]
    elif differences:
        status, action = "unknown", "verify_evidence"
    else:
        status, action = "excluded", "keep_interpretation"
    via = f.get("via")
    if via is None:
        via = sorted({p["via"] for p in f.get("parts") or () if p.get("via")})
    elif not isinstance(via, list):
        via = [via]
    return ImpactItem(
        kind=kind,
        ref=use.ref,
        via=via,
        compared_models=refs,
        binding=f.get("binding"),
        current=f.get("current"),
        scope_key=f.get("scope"),
        selection=f.get("selection"),
        requirement=f.get("requirement"),
        confirmed=f.get("confirmed"),
        pending_transmission=f.get("pendingTransmission"),
        outputs=f.get("outputs", ()),
        result=f.get("result"),
        adopted_result=f.get("adoptedResult"),
        content=f.get("content"),
        dynamic=f.get("dynamic"),
        operations=operations,
        differences=differences,
        status=status,
        action=action,
    )
