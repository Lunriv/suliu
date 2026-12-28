"""U09 的确定判断作为一次性结构化输入。原观察仍是披露、撤回和追溯的依据。"""

from decimal import Decimal
from fractions import Fraction
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, model_validator

from . import analytics, computations, handoffs
from .analytics_io import document
from .computation import engine
from .computation.plan import CalculationError
from .computation.planning import layout
from .computation.refs import LogicError
from .computation.relation_types import Budget, Join
from .computation.request import Binding, Evaluation
from .governance.policy import Target, Use
from .governance.records import Denied, authorized_transaction, decide_use
from .model.descriptor import (
    DataDescriptor,
    DecimalType,
    FieldSpec,
    Integer,
    Scalar,
    Spec,
)
from .service import calculated
from .sources import Sources


class FindingRef(Spec):
    kind: Literal["finding"]
    ref: UUID
    revision: StrictInt = Field(gt=0, le=2**63 - 1)
    claim_ref: UUID


class FindingBinding(Binding):
    target: FindingRef
    revision: None = None


class FindingEvaluation(Evaluation):
    """仅支持同域、单个确定判断、单个即席输出。不能转为可持久化的普通观察。"""

    inputs: tuple[FindingBinding]

    @model_validator(mode="after")
    def inline_only(self) -> Self:
        if (
            self.definition is None
            or self.definition.includes
            or self.definition.inputs != (self.inputs[0].source,)
            or any(isinstance(node, Join) for node in self.definition.nodes)
            or self.combinations
            or self.consistency.mode != "snapshot"
            or self.independent
            or len(self.outputs) != 1
            or self.outputs[0].mode != "inline"
            or self.outputs[0].reuse
        ):
            raise ValueError("inline_finding_required")
        return self


def may_evaluate(tx, ctx):
    try:
        decide_use(tx, ctx, Use("evaluate", Target(kind="domain")))
    except Denied:
        return False
    return True


def _decimal(value, measure, *, nullable=False):
    _, digits, exponent = Decimal(value).as_tuple()
    scale = max(-exponent, 0)
    return FieldSpec(
        value=DecimalType(
            type="decimal",
            precision=max(len(digits) + max(exponent, 0), scale),
            scale=scale,
            unit=measure.unit,
            dimension=measure.dimension,
        ),
        nullable=nullable,
    )


def _integer(value, *, signed=False):
    maximum = 10 ** max(19, len(str(abs(value)))) - 1
    return FieldSpec(
        value=Integer(
            type="integer",
            minimum=-maximum if signed else 0,
            maximum=maximum,
        )
    )


def structured(measured, criterion, measure):
    """已采纳的统计量。循环小数不从显示值恢复，始终保留精确的分子、分母。"""
    statistic = criterion["statistic"]
    result = measured["result"]
    display = result[statistic]
    decimal = Fraction(Decimal(display))
    ratio = decimal
    if statistic == "mean":
        fraction = result["meanFraction"]
        ratio = Fraction(int(fraction["numerator"]), int(fraction["denominator"]))
    counts = {
        "numerator": ratio.numerator,
        "denominator": ratio.denominator,
        "observed": measured["counts"]["observed"],
        "minimumSupport": criterion["minimumSupport"],
        "independentWindows": measured["independentWindows"],
    }
    names = {
        "statistic": statistic,
        "verdict": measured["verdict"],
        "evidenceRole": measured["evidenceRole"],
        "direction": criterion["direction"],
        "independence": measured["independence"],
        "unit": measured["unit"],
    }
    descriptor = DataDescriptor(
        fields={
            **{k: _integer(v, signed=k == "numerator") for k, v in counts.items()},
            **{
                k: FieldSpec(value=Scalar(type="text"), nullable=k == "unit")
                for k in names
            },
            "value": _decimal(display, measure, nullable=True),
            "threshold": _decimal(criterion["threshold"], measure),
        },
        grain="assessment",
        ordered=True,
        coverage="complete",
    )
    return descriptor, {
        **names,
        **{k: str(v) for k, v in counts.items()},
        "value": display if decimal == ratio else None,
        "threshold": criterion["threshold"],
    }


def _evaluate(db, definition, request, descriptor, row, domain):
    (item,) = request.inputs
    (take,) = request.outputs
    slot = item.source
    route = definition.route
    if set(request.parameters) - {p.key for p in definition.definition.parameters}:
        raise LogicError("unknown_parameter", ("parameters",))
    actual = layout(route, slot, descriptor, item.aliases)
    bound = engine.bind(route, {slot: actual})
    budget = Budget.start(db.settings)
    budget.emit(row)
    execution = engine.execute(bound, {slot: [row]}, request.parameters, budget=budget)
    result = execution.outputs[take.key]
    source = {
        "source": slot,
        "target": item.target,
        "domain": domain,
        "paths": sorted(actual.fields),
    }
    info = calculated.present(take, result, explain=True, inputs=[source])
    return info, execution.explain(route, take.key)


def deliver(db, ctx, request: FindingEvaluation, render, *, journal=None):
    (item,) = request.inputs
    target = item.target
    if item.domain and item.domain != ctx.domain:
        raise CalculationError("incompatible_input")
    (take,) = request.outputs
    with authorized_transaction(db, ctx) as tx:
        definition = computations.resolve(
            tx, ctx, request.definition, None, (take.key,)
        )
        if item.source not in definition.route.inputs:
            raise LogicError("unused_finding", ("inputs",))
        observed = analytics.Observations(tx, Sources(db, ctx))
        data, evidence = analytics.describe_finding(
            observed,
            target.ref,
            target.revision,
            for_claim=target.claim_ref,
        )
        selected = next(
            entry
            for entry in data["claims"]
            if entry["claimRef"] == str(target.claim_ref)
        )
        field = selected["calculationInput"]
        judgment = selected["judgment"]
        descriptor, row = field["descriptor"], field["row"]
        info, steps = _evaluate(db, definition, request, descriptor, row, ctx.domain)
        info["evidence"] = {
            "nature": "assessment",
            "claimRef": selected["claimRef"],
            "assessmentRef": selected["assessmentRef"],
            "evidenceRole": judgment["evidenceRole"],
            "independence": judgment["independence"],
            "methodVersion": judgment["methodVersion"],
            "newObservation": False,
        }
        ref = uuid4()
        supplied = calculated.offered(info)
        approval = handoffs.prepare_evidence(
            tx,
            ctx,
            ref,
            tuple(obs.handoff for obs in observed.inputs),
            kind="finding",
            supplied=supplied,
            evidence={
                **evidence,
                **info["evidence"],
                "actions": ["analyze", "evaluate"],
                "method": "finding_calculation",
                "inputs": [obs.basis for obs in observed.inputs],
                "source": document(item.source),
                "paths": info["resolvedInputs"][0]["paths"],
                "steps": steps,
                "members": info["members"],
                "truncated": info["truncated"],
                "coverage": info["coverage"],
            },
        )
        if journal:
            journal(tx, ref)
        return (
            render({"outputs": [info], "failures": [], "deliveryRef": ref}),
            ref,
            approval,
        )
