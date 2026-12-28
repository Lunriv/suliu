"""验证登记权限并保存定义及不可变的修订记录，两步共用一个事务。"""

from dataclasses import asdict, replace
from typing import Literal
from uuid import UUID

from .context import RequestContext
from .database import Database, Session
from .governance.evolution import ImpactPage, ImpactRequest
from .governance.policy import Target, Use
from .governance.records import authorized_transaction, require
from .model.comparison import (
    Assessment,
    Difference,
    Operation,
    assess_contract,
    compare_contract,
)
from .model.descriptor import ContractBody, Draft, MappingBody, ServiceContract, Spec
from .model.mapping import MappingRequest, MappingResolution, resolve_mapping
from .model.registry import (
    Definition,
    DefinitionError,
    Domain,
    Receipt,
    RetirementDecision,
    check_retirement,
    get_revision,
    issue_revision,
    model_view,
    record_retirement,
    register_model,
)
from .revision_usage import RetirementImpact, retirement_impact, usage_page


class RetirementResult(Spec):
    revision: UUID
    outcome: Literal["recorded", "blocked"]
    decision: RetirementDecision | None
    impact: RetirementImpact

    def fit(self, budget):
        result = self
        while (
            result.impact.items
            and len(result.model_dump_json(by_alias=True).encode()) > budget
        ):
            page = self.impact.model_copy(
                update={"items": result.impact.items[:-1], "truncated": True}
            )
            result = self.model_copy(update={"impact": page})
        return result


class Definitions:
    def __init__(
        self,
        db: Database,
        context: RequestContext,
        *,
        confirm=lambda value: value,
    ):
        self.db = db
        self.context = context
        self.domain = Domain(context.identity.organization, context.domain)
        self.confirm = confirm

    def _revision_basis(
        self, tx: Session, action: str, ref: UUID, domain: str | None = None
    ) -> str:
        ctx = replace(self.context, domain=domain) if domain else self.context
        return require(tx, ctx, Use(action, Target(kind="revision", ref=ref)))

    def _dependency(self, tx: Session, draft: Draft):
        if isinstance(draft.body, ContractBody):
            self._revision_basis(tx, "bind", draft.body.model_revision)
        if isinstance(draft.body, ServiceContract):
            return {
                str(ref): self._revision_basis(tx, "bind", ref)
                for ref in draft.body.models
            }
        if isinstance(draft.body, MappingBody):
            # 同一确定修订可以承担两个角色，绑定资格只核一次。
            checked = {}
            result = {}
            for end in (draft.body.source, draft.body.target):
                key = (end.domain, end.revision)
                if key not in checked:
                    checked[key] = self._revision_basis(
                        tx, "bind", end.revision, end.domain
                    )
                result[end.role] = checked[key]
            return result
        return None

    def register(
        self,
        target: Definition | UUID,
        draft: Draft,
        previous: UUID | None,
    ) -> Receipt:
        with authorized_transaction(self.db, self.context) as tx:
            use = (
                Use("revise", Target(kind="definition", ref=target))
                if isinstance(target, UUID)
                else Use("register", Target(kind="domain"))
            )
            basis = require(tx, self.context, use)
            self._dependency(tx, draft)
            return self.confirm(
                register_model(tx, self.domain, target, draft, previous, basis)
            )

    def issue(self, revision: UUID, previous: UUID | None, review: str) -> Receipt:
        with authorized_transaction(self.db, self.context) as tx:
            basis = self._revision_basis(tx, "issue", revision)
            target = get_revision(tx, self.domain, revision)
            endpoints = self._dependency(tx, target.draft)
            issue_revision(
                tx,
                self.domain,
                target,
                previous,
                {
                    "basis": basis,
                    "review": review,
                    **({"endpoints": endpoints} if endpoints else {}),
                    "identity": asdict(self.context.identity),
                    "purpose": self.context.purpose,
                    "scope": self.context.scope,
                },
            )
            return self.confirm(
                Receipt(target.definition_id, revision, target.number, True)
            )

    def retire(self, revision, action, applies_to, reason, effective_at):
        with authorized_transaction(self.db, self.context) as tx:
            basis = self._revision_basis(tx, "retire", revision)
            review = require(tx, self.context, Use("trace", Target(kind="domain")))
            target = get_revision(tx, self.domain, revision, change=True)
            check_retirement(tx, target, action, applies_to)
            impact = retirement_impact(tx, revision)
            impact.check_scope(tx, self.context)
            decision = None
            if action == "stop_adoption" or not (
                impact.bindings
                or impact.selections
                or impact.products
                or impact.releases
                or impact.calculations
                or impact.virtual_selections
            ):
                decision = record_retirement(
                    tx,
                    revision,
                    action,
                    applies_to,
                    effective_at,
                    reason,
                    {
                        "basis": basis,
                        "review": review,
                        "identity": asdict(self.context.identity),
                        "purpose": self.context.purpose,
                        "scope": self.context.scope,
                        "impact": impact.model_dump(
                            mode="json", exclude={"items", "truncated"}
                        ),
                    },
                )
            result = RetirementResult(
                revision=revision,
                outcome="recorded" if decision else "blocked",
                decision=decision,
                impact=impact,
            )
            return self.confirm(result.fit(self.db.settings.max_response_bytes))

    def _comparison_inputs(self, tx, keys, *, mapped):
        """同一请求按域、修订取一次比较依据，按原角色次序返回。"""
        revisions = {}

        def load(domain, ref):
            if (domain, ref) not in revisions:
                self._revision_basis(tx, "compare", ref, domain.key)
                revisions[domain, ref] = get_revision(tx, domain, ref)
            return revisions[domain, ref]

        def resolve(domain, target):
            body = target.draft.body
            if isinstance(body, ContractBody):
                return model_view(
                    domain, load(domain, body.model_revision), contract=target
                )
            return model_view(domain, target)

        targets = [(domain, load(domain, ref)) for domain, ref in keys]
        if mapped:
            if any(not rev.issued for _, rev in targets):
                raise DefinitionError("unissued_revision", "revision")
        elif targets[0][1].definition_id != targets[1][1].definition_id:
            raise DefinitionError("reference_conflict", "readerRevision")
        return tuple((rev, resolve(domain, rev)) for domain, rev in targets)

    def compare_mapping(
        self,
        writer: UUID,
        reader: UUID,
        operations: tuple[Operation, ...],
        mapping: MappingRequest,
    ) -> MappingResolution:
        with authorized_transaction(self.db, self.context) as tx:
            keys = (
                (Domain(self.domain.organization, mapping.writer_domain), writer),
                (Domain(self.domain.organization, mapping.reader_domain), reader),
            )
            (_, left), (_, right) = self._comparison_inputs(tx, keys, mapped=True)
            candidates = {}
            for ref in dict.fromkeys(mapping.revisions):
                self._revision_basis(tx, "compare", ref)
                revision = get_revision(tx, self.domain, ref)
                if not revision.issued:
                    raise DefinitionError("unissued_revision", "revision")
                if not isinstance(revision.draft.body, MappingBody):
                    raise DefinitionError("kind_conflict", "mapping.revisions")
                candidates[ref] = revision.draft.body
            return self.confirm(
                resolve_mapping(
                    left, right, mapping, operations, self.context.purpose, candidates
                )
            )

    def compare(
        self,
        writer: UUID,
        reader: UUID,
        operations: tuple[Operation, ...],
        *,
        detailed=False,
        impact: ImpactRequest | None = None,
    ) -> list[Difference] | list[Assessment] | ImpactPage:
        with authorized_transaction(self.db, self.context) as tx:
            keys = ((self.domain, writer), (self.domain, reader))
            (source, left), (consumer, right) = self._comparison_inputs(
                tx, keys, mapped=False
            )
            if left.definition_id != right.definition_id:
                raise DefinitionError("reference_conflict", "modelRevision")
            compare = assess_contract if detailed or impact else compare_contract
            result = compare(
                left.descriptor,
                right.descriptor,
                operations,
                writer_changes=left.changes,
                reader_changes=right.changes,
            )
            if not impact:
                return result
            require(tx, self.context, Use("trace", Target(kind="domain")))
            anchor = source if impact.baseline == "writer" else consumer
            if not anchor.issued:
                raise DefinitionError("unissued_revision", "baseline")
            return usage_page(
                tx,
                self.context,
                anchor.revision,
                left,
                right,
                impact,
                result,
                self.db.settings.max_response_bytes,
            )
