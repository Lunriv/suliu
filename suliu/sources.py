"""来源登记、批次接收和读取。接入记录与数据内容在同一事务中写入。"""

from dataclasses import asdict, dataclass, replace
from typing import Any, Literal
from uuid import UUID

from . import datasets, ingestion, managed, storage
from .access import Projection, expand, origin
from .computation.plan import Plan, Result
from .computation.postgres import evaluate
from .context import RequestContext
from .database import Database, Session
from .governance.policy import NO_CONTROLS, Controls, Permissions, Target, Use
from .governance.records import (
    audit,
    authorized_transaction,
    decide_use,
    require,
)
from .model.changes import Change
from .model.descriptor import Path
from .model.observations import FieldMapping
from .model.segments import Segment
from .model.validation import Predicate
from .source_progress import progress, receive


@dataclass(frozen=True)
class SourceTarget:
    ref: UUID
    kind: Literal["source_slice"] = "source_slice"


def source_input(tx: Session, ctx: RequestContext, ref: UUID):
    domain = ingestion.domain_of(ctx)
    item = ingestion.get_submission(tx, domain, ref)
    if not item.records:
        raise ingestion.IntakeError("not_found")
    return item, ingestion.inspect_input(tx, domain, item.binding.contract)


def readable(
    tx: Session, item: ingestion.Submission, p: Permissions, limit: int
) -> bool:
    """回执与能力发现只验证当前范围可打开，不读取正文。"""
    if not item.records or not p.read:
        return False
    scope = storage.ReadScope(
        p.read, p.positions, p.allow_partial, p.max_members or limit
    )
    try:
        scope.admitted_positions(item.batch.coverage, item.batch.valid, limit)
        storage.choose_representations(tx, {item.id})
    except storage.ReadError:
        return False
    return True


class Sources:
    def __init__(
        self, db: Database, ctx: RequestContext, *, confirm=lambda value: value
    ):
        self.db = db
        self.ctx = ctx
        self.confirm = confirm

    def _confirm_binding(self, tx, result, model, observations, mappings):
        if observations or mappings:
            require(tx, self.ctx, Use("manage_source_metadata", Target(kind="domain")))
            if mappings:
                require(
                    tx,
                    self.ctx,
                    Use(
                        "describe_revision", Target(kind="revision", ref=model.revision)
                    ),
                )
            ingestion.link_observations(
                tx, ingestion.domain_of(self.ctx), result, model, observations, mappings
            )
        self.confirm(result)
        return result

    def register(
        self,
        key: str,
        contract: UUID,
        trusted_keys: bool,
        observations: tuple[UUID, ...] = (),
        mappings: tuple[FieldMapping, ...] = (),
    ) -> ingestion.Binding:
        with authorized_transaction(self.db, self.ctx) as tx:
            require(tx, self.ctx, Use("bind", Target(kind="revision", ref=contract)))
            basis = require(
                tx,
                self.ctx,
                Use(
                    "register_source", Target(kind="domain"), trusted_keys=trusted_keys
                ),
            )
            model = ingestion.inspect_input(tx, ingestion.domain_of(self.ctx), contract)
            result = ingestion.register_source(
                tx, self.ctx, basis, key, model, trusted_keys
            )
            return self._confirm_binding(tx, result, model, observations, mappings)

    def rebind(
        self,
        source: UUID,
        previous: int,
        contract: UUID,
        observations: tuple[UUID, ...] = (),
        mappings: tuple[FieldMapping, ...] = (),
    ) -> ingestion.Binding:
        with authorized_transaction(self.db, self.ctx) as tx:
            require(tx, self.ctx, Use("bind", Target(kind="revision", ref=contract)))
            basis = require(
                tx,
                self.ctx,
                Use("rebind", Target(kind="source", ref=source, binding=previous)),
            )
            model = ingestion.inspect_input(tx, ingestion.domain_of(self.ctx), contract)
            result = ingestion.rebind(tx, self.ctx, basis, source, previous, model)
            return self._confirm_binding(tx, result, model, observations, mappings)

    def submit(
        self,
        source: UUID,
        revision: int,
        members: list[Any],
        expected: int | None,
        key: str | None,
        change: Change | None = None,
        *,
        segment: Segment | None = None,
        volumes=(),
        store=None,
    ) -> tuple[ingestion.Submission, bool]:
        use = Use(
            "submit",
            Target(kind="source", ref=source, binding=revision),
            file=bool(volumes),
        )
        refs = []
        if volumes:
            with authorized_transaction(self.db, self.ctx) as tx:
                basis = require(tx, self.ctx, use)
                current, _ = ingestion.current_binding(
                    tx, ingestion.domain_of(self.ctx), source
                )
                if current.revision != revision and key is None:
                    raise ingestion.IntakeError("binding_conflict")
                refs = storage.reserve_originals(tx, basis, store, volumes)
        bound = False
        try:
            versions = [store.put(ref, v) for ref, v in zip(refs, volumes, strict=True)]
            with authorized_transaction(self.db, self.ctx) as tx:
                # 写原件跨过事务边界，绑定实收时须使用当前许可。
                basis = require(tx, self.ctx, use)
                result, created = ingestion.accept_submission(
                    tx,
                    self.ctx,
                    basis,
                    source,
                    revision,
                    members,
                    expected,
                    key,
                    change,
                    tuple(v.digest for v in volumes),
                    segment,
                )
                if created:
                    if segment:
                        receive(tx, result, segment)
                    storage.store_submission(tx, result.id, members)
                    if refs:
                        storage.bind_originals(tx, result.id, refs, volumes, versions)
                else:
                    self._receipt(tx, result)
                self.confirm(result)
            bound = created
            return result, created
        finally:
            if refs and not bound:
                storage.discard_candidates(self.db, store, refs)

    def progress(self, source, revision, generation, partition, limit, cursor):
        with authorized_transaction(self.db, self.ctx) as tx:
            require(
                tx,
                self.ctx,
                Use(
                    "inspect_source_progress",
                    Target(kind="source", ref=source, binding=revision),
                ),
            )
            result = progress(
                tx, self.ctx, source, revision, generation, partition, limit, cursor
            )
            self.confirm(result)
            return result

    def _receipt(self, tx, submission):
        parents, binding = ingestion.submission_origins(
            tx, ingestion.domain_of(self.ctx), [submission.id]
        )[submission.id]
        use = Use(
            "receipt",
            Target(kind="submission", ref=submission.id),
            binding_revision=binding,
            input_positions=submission.batch.valid,
        )
        decision = decide_use(tx, self.ctx, use, ancestors=parents)
        audit(tx, self.ctx, use, "allowed", decision.grant_id)
        return decision.permissions

    def receipt(self, ref: UUID, dataset: UUID | None = None, *, quality=False):
        with authorized_transaction(self.db, self.ctx) as tx:
            submission = ingestion.get_submission(
                tx, ingestion.domain_of(self.ctx), ref
            )
            permissions = self._receipt(tx, submission)
            if self.db.settings.files:
                submission = replace(
                    submission,
                    originals=storage.original_receipts(
                        tx,
                        ref,
                        asdict(self.ctx.identity),
                        self.db.settings.files.binding,
                    ),
                )
            usable = readable(tx, submission, permissions, self.db.settings.max_members)
            pending = (
                ingestion.outstanding(submission, ingestion.disputed(tx, [ref]))
                if submission.change and not dataset
                else {}
            )
            assessment = (
                datasets.assess_in(
                    tx,
                    self.ctx,
                    dataset,
                    submission,
                    self.db.settings.max_members,
                    quality=quality,
                )
                if dataset
                else None
            )
            return (
                submission,
                SourceTarget(ref) if usable else None,
                permissions.describe,
                pending,
                assessment,
            )

    def resolve_in(
        self,
        tx: Session,
        target: SourceTarget,
        fields: tuple[Path, ...],
        predicate: Predicate | None,
        expressions: tuple[Path, ...] = (),
        recipient: str | None = None,
        match_keys: tuple[Path, ...] = (),
        controls: Controls = NO_CONTROLS,
        identified=None,
        *,
        selected: tuple[int, ...] | None = None,
    ) -> tuple[storage.SourceSlice, Projection | None]:
        """有确定原件位置的内部调用按相同位置核权、记录和读取。"""
        submission, model = identified or source_input(tx, self.ctx, target.ref)
        binding, batch = submission.binding, submission.batch
        use = Use(
            "project",
            Target(kind="submission", ref=submission.id),
            fields=expand(model, fields),
            predicate=predicate,
            recipient=recipient,
            expressions=expand(model, expressions),
            match_keys=expand(model, match_keys),
            controls=controls,
            binding_revision=binding.revision,
            positions=selected or (),
            input_positions=batch.valid if selected is None else selected,
        )
        decision = decide_use(tx, self.ctx, use, ancestors=origin(submission, model))
        p = decision.permissions
        ref = audit(
            tx,
            self.ctx,
            use,
            "allowed",
            decision.grant_id,
            dependencies=sorted(decision.dependencies),
            fields=sorted(set(use.fields)),
            expressions=sorted(set(use.expressions)),
            predicate=decision.predicate_index(use),
            **({"positions": selected} if selected is not None else {}),
        )
        scope = storage.ReadScope(
            frozenset(use.fields),
            p.positions if selected is None else frozenset(selected),
            p.allow_partial,
            p.max_members or batch.received,
            p.internal,
            predicate,
            ref,
            use.operands,
        )
        fixed = storage.resolve_slice(
            submission=target.ref,
            source=binding.source,
            binding_revision=binding.revision,
            model=model,
            received=batch.received,
            valid=batch.valid,
            coverage=batch.coverage,
            missing=batch.missing,
            excess=batch.excess,
            scope=scope,
            max_members=self.db.settings.max_members,
            selected=selected,
        )
        return fixed, Projection(ref, decision, use)

    def _audit_empty(self, tx: Session, result: storage.ReadResult, target=None):
        if result.decision_ref and not result.members and not result.truncated:
            audit(
                tx,
                self.ctx,
                Use(
                    "read",
                    target
                    or Target(kind="submission", ref=result.direct_source.submission),
                ),
                "empty",
                decision=str(result.decision_ref),
            )

    def evaluate(
        self, target: SourceTarget | managed.ManagedTarget, plan: Plan
    ) -> Result:
        with authorized_transaction(self.db, self.ctx) as tx:
            return self.evaluate_in(tx, target, plan)[0]

    def prepare_in(
        self,
        tx: Session,
        target,
        plan: Plan,
        recipient,
        revision,
        *,
        match_keys=(),
        controls=NO_CONTROLS,
        identified=None,
        trail=(),
    ):
        """沿用查询的输入绑定和授权流程。组合可按来源契约定位，单端沿用模型修订。"""
        if isinstance(target, SourceTarget):
            fixed, projection = self.resolve_in(
                tx,
                target,
                plan.projections,
                plan.predicate,
                plan.expressions,
                recipient,
                match_keys,
                controls,
                identified,
            )
        else:
            fixed, projection = managed.resolve(
                tx,
                self.ctx,
                target,
                plan,
                recipient,
                self.db.settings.max_members,
                match_keys=match_keys,
                controls=controls,
                identified=identified,
                trail=trail,
            )
        if (
            revision is not None
            and revision != fixed.model.revision
            and not (match_keys and revision == fixed.model.contract_revision)
        ):
            raise ingestion.IntakeError("revision_conflict")
        return fixed, projection

    def evaluate_in(
        self,
        tx: Session,
        target: SourceTarget | managed.ManagedTarget,
        plan: Plan,
        *,
        recipient: str | None = None,
        revision: UUID | None = None,
    ) -> tuple[Result, Projection | None]:
        """求值只产生临时结果。请求交付时可在本事务内继续核验。"""
        fixed, projection = self.prepare_in(tx, target, plan, recipient, revision)
        role = "source" if isinstance(target, SourceTarget) else "dataset"
        return self.evaluate_fixed(tx, plan, fixed, projection, role, 0)

    def evaluate_fixed(self, tx, plan, fixed, projection, role, ordinal):
        if projection and projection.processing:
            fixed = managed.expand_values(tx, fixed, projection)
        result = evaluate(
            tx,
            plan,
            fixed,
            role=role,
            ordinal=ordinal,
            max_members=self.db.settings.max_members,
            max_bytes=self.db.settings.max_response_bytes,
        )
        self._audit_empty(
            tx, result.read, projection.use.target if projection else None
        )
        return result, projection

    def read(
        self,
        target: SourceTarget,
        fields: tuple[Path, ...],
        limit: int | None = None,
        *,
        predicate: Predicate | None = None,
    ) -> storage.ReadResult:
        with authorized_transaction(self.db, self.ctx) as tx:
            fixed, _ = self.resolve_in(tx, target, fields, predicate)
            upper = self.db.settings.max_members
            result = storage.open_read(
                tx, fixed, fields, upper if limit is None else min(limit, upper)
            )
            self._audit_empty(tx, result)
            return result
