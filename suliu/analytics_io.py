"""分析、探索与检索共用查询的输入绑定、授权和交付机制。"""

from dataclasses import asdict, dataclass, replace
from functools import cached_property
from hashlib import sha256
from json import dumps
from typing import Literal, Self
from uuid import UUID, uuid4

from fastapi.responses import JSONResponse
from pydantic import Field, StrictInt, model_validator

from . import storage
from .access import Projection
from .analysis import records
from .analysis.methods import identity_values, is_measure
from .api import ResponseTooLarge, UseRequest, bind_delivery
from .computation.plan import CalculationError, Output, Plan, ResultBasis
from .governance.policy import Target, Use
from .governance.records import decide_use, require
from .model.descriptor import Path, Spec
from .model.targets import Content, Current, Reference
from .model.validation import Predicate
from .sources import Sources, SourceTarget


class Scope(UseRequest):
    scope: tuple[Literal["batch"]] = ("batch",)


class ObservationRequest(Spec):
    role: Literal["source", "dataset"]
    ordinal: StrictInt = Field(ge=0, le=0)
    target: Reference | Current | Content
    revision: UUID | None = None

    @model_validator(mode="after")
    def matches_role(self) -> Self:
        if (self.role == "source") != isinstance(self.target, Reference):
            raise ValueError("input_role")
        return self

    @property
    def address(self):
        if isinstance(self.target, Reference):
            return SourceTarget(self.target.ref)
        return self.target


def authorize(tx, ctx, action):
    return require(tx, ctx, Use(action, Target(kind="domain")))


def audience(ctx):
    return {
        "identity": asdict(ctx.identity),
        "domain": ctx.domain,
        "purpose": ctx.purpose,
        "scope": ctx.scope,
    }


def digest(value) -> str:
    canonical = dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


def document(value):
    return value.model_dump(mode="json", by_alias=True, exclude_none=True)


def _pin(item, fixed):
    target = item.target
    if isinstance(target, Current):
        anchors = tuple(
            dict.fromkeys(
                g.basis.selection if g.basis else g.adoption for g in fixed.selections
            )
        )
        target = target.model_copy(update={"selections": anchors})
    return item.model_copy(update={"target": target, "revision": fixed.model.revision})


def _virtual_inputs(prior):
    """登记号只固定规则。每次准入还需核对这次实际绑定的上游版和可读范围。"""
    if not prior.processing:
        return []
    return [
        {
            "content": str(part.content),
            "evaluation": document(part.invocation.fixed(part.key)),
            "inputs": [
                {
                    "positions": tuple(opened.fixed.positions),
                    "internal": [
                        [document(c) for c in segment.scope.internal]
                        for segment in opened.fixed.parts
                    ],
                    "virtual": _virtual_inputs(opened.prior),
                }
                for opened in part.invocation.opened.values()
            ],
        }
        for part in prior.processing.computed
        if part.size is None
    ]


@dataclass(frozen=True)
class Prepared:
    item: ObservationRequest
    fixed: storage.FixedSlice
    plan: Plan
    prior: Projection

    @cached_property
    def key(self):
        """重跑前只比较已固定的逻辑切面和资格。禁止据此跳过实际的披露复核。"""
        return digest(
            {
                "input": document(self.item),
                "plan": document(self.plan),
                "positions": tuple(self.fixed.positions),
                "virtual": _virtual_inputs(self.prior),
                "sources": [
                    [
                        str(
                            part.submission or self.fixed.selections[part.group].content
                        ),
                        part.positions,
                        [document(c) for c in part.scope.internal],
                    ]
                    for part in self.fixed.parts
                ],
            }
        )

    def upper_bound(self, max_members):
        """未求值的虚拟版行数未知。按真实读取端实施的上限预留。"""
        proof = self.prior.processing
        if proof and any(part.size is None for part in proof.computed):
            rights = self.prior.decision.permissions
            cap = min(max_members, rights.max_members or max_members)
            return (
                min(cap, len(rights.positions)) if rights.positions is not None else cap
            )
        return len(self.fixed.positions)

    def evaluate(self, tx, sources):
        result, prior = sources.evaluate_fixed(
            tx, self.plan, self.fixed, self.prior, self.item.role, self.item.ordinal
        )
        return Observation(self.item, result, prior)


def prepare(
    tx,
    sources: Sources,
    item: ObservationRequest,
    fields: dict[str, Path],
    predicate: Predicate | None = None,
    *,
    identified=None,
) -> Prepared:
    plan = Plan(
        outputs=tuple(Output(key=key, path=path) for key, path in fields.items()),
        predicate=predicate,
    )
    fixed, prior = sources.prepare_in(
        tx,
        item.address,
        plan,
        sources.ctx.identity.response_recipient,
        item.revision,
        identified=identified,
    )
    # 投影裁定已经按本次成员和祖先限制裁剪说明权。交付时再按实际读取范围复核。
    if not prior.decision.permissions.describe.issuperset(prior.use.fields):
        # 拒绝时由治理模块定位实际生效的禁令，保留审计依据与可见边界。
        ancestors = (
            prior.processing.ancestors
            if prior.processing
            else (
                fixed.source,
                fixed.model.contract_revision,
                fixed.model.revision,
                fixed.model.definition_id,
            )
        )
        decide_use(
            tx,
            sources.ctx,
            replace(prior.use, action="describe", recipient=None, predicate=None),
            ancestors=ancestors,
        )
    return Prepared(_pin(item, fixed), fixed, plan, prior)


@dataclass(frozen=True)
class Origin:
    submission: UUID | None
    content: UUID | None
    position: int
    paths: frozenset[Path]

    @property
    def coordinate(self):
        if self.submission:
            return {"submission_id": str(self.submission)}
        return {"content_id": str(self.content)}


@dataclass(frozen=True)
class Observation:
    item: ObservationRequest
    result: ResultBasis
    prior: Projection

    @property
    def read(self):
        return self.result.read

    @property
    def descriptor(self):
        return self.result.descriptor

    @property
    def handoff(self):
        return self.result, self.prior

    @property
    def basis(self):
        return {
            "input": document(self.item),
            "positions": self.read.positions,
            "coverage": self.result.descriptor.coverage,
            "truncated": self.read.truncated,
            "projection": [document(o) for o in self.result.bound.plan.outputs],
            "predicate": self.prior.decision.predicate_index(self.prior.use),
        }

    def origins(self):
        """按实际入选成员还原来源。组合或补丁输出的一行可以有多个原始贡献。"""
        positions = set(self.read.positions)
        found = {p: [] for p in positions}
        for logical, src, paths in self.result.source_dependencies():
            values = paths & self.result.bound.value_paths
            if not values:
                continue
            content = (
                self.read.slice.selections[src.group].content
                if src.submission is None
                else None
            )
            for pos, original in zip(logical, src.positions, strict=True):
                if pos in positions:
                    found[pos].append(Origin(src.submission, content, original, values))
        if not all(found.values()):
            raise CalculationError("incomplete_input")
        return [found[p] for p in self.read.positions]


def note_exposure(tx, pending, observed):
    """检索与分析只登记本次投影实际读到的单列键或无键度量，不补读隐藏字段。"""
    if not isinstance(pending.item.target, Reference) or not observed.read.members:
        return False
    keys = pending.fixed.descriptor.key
    if len(keys) != 1:
        return False
    units, anonymous = [], []
    for output in pending.plan.outputs:
        spec = observed.descriptor.fields[output.key].value
        values = identity_values(spec, observed.read.members, output.key)
        if output.path == keys[0]:
            units.extend(digest(["key", output.path, v]) for v in values)
        elif is_measure(spec):
            anonymous.append(
                digest(["column", output.path, sorted(map(digest, values))])
            )
    return records.note_exposure(
        tx,
        pending.fixed.source,
        pending.item.revision,
        observed.prior.ref,
        units,
        anonymous,
    )


def coverage_of(observations):
    levels = {obs.descriptor.coverage for obs in observations}
    return next(
        level for level in ("partial", "unknown", "complete") if level in levels
    )


def deliver(
    request, tx, ctx, observations, *, kind, model, body, evidence, delivery_ref=None
):
    """返回前先核公开编码和大小，交接与本次观察在同一事务内确认。"""
    from .evaluations import prepare_evidence

    ref = delivery_ref or uuid4()
    response = JSONResponse(
        document(model.model_validate(body | {"deliveryRef": ref})),
        headers={"X-Delivery-Ref": str(ref)},
    )
    if len(response.body) > request.state.db.settings.max_response_bytes:
        raise ResponseTooLarge
    approval = prepare_evidence(
        tx,
        ctx,
        ref,
        tuple(obs.handoff for obs in observations),
        kind=kind,
        evidence={
            "inputs": [obs.basis for obs in observations],
            "coverage": coverage_of(observations),
            "truncated": any(obs.read.truncated for obs in observations),
            **evidence,
        },
    )
    bind_delivery(request, ctx, ref, approval)
    return response
