"""已保存结果保留自身坐标和读取依据。只投影实存端，不执行原计算。"""

from dataclasses import dataclass, replace
from functools import cached_property
from typing import Annotated, Literal

from pydantic import Field, StrictInt, TypeAdapter

from . import materializations, storage
from .access import Projection
from .analytics_io import ObservationRequest, digest, document
from .computation.plan import CalculationError, Output, Plan
from .computation.refs import InputRef
from .computation.relation_types import field, project, projected_key, raw
from .computation.request import Binding, ResultRef
from .evaluation_inputs import Consumed, Demand
from .governance.policy import Controls
from .governance.records import Denied
from .model.descriptor import DataDescriptor, Spec


class ResultRequest(Spec):
    role: Literal["result"]
    ordinal: StrictInt = Field(ge=0, le=0)
    target: ResultRef


type AnalysisInput = Annotated[
    ObservationRequest | ResultRequest, Field(discriminator="role")
]
analysis_input = TypeAdapter(AnalysisInput)


@dataclass(frozen=True)
class RetainedObservation:
    item: ResultRequest
    descriptor: DataDescriptor
    read: storage.ReadBasis
    handoff: Consumed
    plan: Plan
    prior: Projection

    @property
    def basis(self):
        return {
            "input": document(self.item),
            "positions": self.read.positions,
            "coverage": self.descriptor.coverage,
            "truncated": self.read.truncated,
            "projection": [document(o) for o in self.plan.outputs],
        }


@dataclass(frozen=True)
class PreparedResult:
    item: ResultRequest
    opened: materializations.ResultInput
    descriptor: DataDescriptor
    plan: Plan

    @property
    def fixed(self):
        return self.opened.fixed

    @property
    def prior(self):
        return self.opened.prior

    @cached_property
    def key(self):
        return digest(
            {
                "input": document(self.item),
                "plan": document(self.plan),
                "positions": self.fixed.positions,
                "restrictions": [document(c) for c in self.fixed.scope.internal],
            }
        )

    def upper_bound(self, max_members):
        return len(self.fixed.positions)

    def evaluate(self, tx, sources):
        read = self.opened.read(tx, sources.db.settings.max_members)
        actual = self.opened.entered(read)
        rows = []
        for record in read.members:
            row = {}
            for out in self.plan.outputs:
                project(row, out.key, raw(record, out.path))
            rows.append(row)
        projection = replace(
            read, fields=tuple((o.key,) for o in self.plan.outputs), members=rows
        )
        return RetainedObservation(
            self.item, self.descriptor, projection, actual, self.plan, self.prior
        )


def prepare_result(tx, sources, item, method, predicate):
    if predicate or method.criterion and method.criterion.independent_by:
        raise CalculationError("incompatible_input")
    pending = project_result(tx, sources, item, method.fields())
    method.check(pending.descriptor)
    return pending


def project_result(tx, sources, item, fields, *, identified=None):
    plan = Plan(outputs=tuple(Output(key=k, path=p) for k, p in fields.items()))
    request = Binding(source=InputRef(role=item.role), target=item.target)
    need = Demand(plan.projections, (), (), Controls())
    ctx = sources.ctx
    if identified:
        opened = materializations.opened(
            tx,
            sources.db,
            ctx,
            identified,
            request,
            need,
            ctx.identity.response_recipient,
            (),
        )
    else:
        opened = materializations.prepare_result(
            tx,
            sources.db,
            ctx,
            None,
            request,
            need,
            ctx.identity.response_recipient,
            (),
        )
    permitted = opened.prior.decision
    if not permitted.permissions.describe.issuperset(opened.layout.fields):
        raise Denied(opened.prior.use, "description_required", permitted.grant_id)
    model = opened.fixed.descriptor
    projected = model.model_copy(
        update={
            "fields": {out.key: field(model, out.path) for out in plan.outputs},
            "key": projected_key(model, plan.outputs),
        }
    )
    return PreparedResult(item, opened, projected, plan)
