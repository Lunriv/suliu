"""从固定的来源切面取得授权目标与字段依据，不生成公开目录或交付物。"""

from dataclasses import asdict, dataclass, replace
from uuid import UUID

from psycopg.types.json import Jsonb

from . import ingestion, storage
from .computation.plan import ResultBasis
from .context import RequestContext
from .database import Database, Session
from .governance.policy import Decision, Target, Use
from .governance.records import (
    Denied,
    audit,
    audit_disclosure,
    authorized_transaction,
    decide_processing,
    decide_use,
    recheck,
    record_disclosure,
)
from .model.descriptor import FieldSpec, Path, leaf_paths
from .model.registry import ResolvedModel
from .model.validation import Predicate
from .storage import ReadResult


@dataclass(frozen=True)
class FieldInfo:
    path: Path
    field: FieldSpec
    predicates: tuple[Predicate, ...]


def origin(item: ingestion.Submission, model: ResolvedModel) -> tuple[UUID, ...]:
    return (
        item.binding.source,
        item.binding.contract,
        model.revision,
        model.definition_id,
    )


def expand(model: ResolvedModel, paths: tuple[Path, ...]) -> tuple[Path, ...]:
    leaves = []
    for path in paths:
        try:
            field = model.descriptor.field(path)
        except (KeyError, IndexError):
            # 未知路径没有可登记的字段许可，与不可见路径交给同一次授权判断。
            leaves.append(path)
        else:
            leaves.extend(leaf_paths(field.value, path))
    return tuple(leaves)


def describe(db: Database, ctx: RequestContext, ref: UUID) -> tuple[FieldInfo, ...]:
    """只供获准字段说明，不交出完整模型或丢失依据的集合键。"""
    with authorized_transaction(db, ctx) as tx:
        domain = ingestion.domain_of(ctx)
        item = ingestion.get_submission(tx, domain, ref)
        model = ingestion.inspect_input(tx, domain, item.binding.contract)
        use = Use(
            "describe",
            Target(kind="submission", ref=ref),
            binding_revision=item.binding.revision,
            input_positions=item.batch.valid,
        )
        decision = decide_use(tx, ctx, use, ancestors=origin(item, model))
        p = decision.permissions
        audit(tx, ctx, use, "allowed", decision.grant_id, fields=sorted(p.describe))
        return tuple(
            FieldInfo(
                path,
                model.descriptor.field(path),
                tuple(c for c in p.filters if c.path == path),
            )
            for path in sorted(p.describe)
        )


@dataclass(frozen=True)
class Processing:
    principal: RequestContext
    inputs: list[tuple[Use, tuple[UUID, ...]]]
    grants: dict[UUID, Decision]
    selections: tuple[storage.Selection, ...]
    ancestors: tuple[UUID, ...]

    visible: bool
    membership: dict[UUID, tuple[int, ...]]
    member_origin: tuple[UUID, int] | None = None
    computed: tuple = ()

    def review(self, tx, ctx, *, coordinate):
        if coordinate:
            storage.share_content(tx, storage.selected_contents(self.selections))
            if self.grants:
                ingestion.share_submissions(tx, list(self.grants))
        for item in self.computed:
            item.review(tx, coordinate=coordinate)
        if not self.inputs:
            return
        decide_processing(
            tx,
            self.principal,
            self.inputs,
            consumer=replace(ctx, domain=self.principal.domain),
            prior=self.grants,
            visible=self.visible,
        )


@dataclass(frozen=True)
class Projection:
    """仅供本次查询在交付时复核。外部请求不能提交或复用。"""

    ref: UUID
    decision: Decision
    use: Use
    processing: Processing | None = None


@dataclass(frozen=True)
class Disclosure:
    ref: UUID
    decision: Decision
    use: Use
    ancestors: tuple[UUID, ...]
    processing: Processing | None = None
    origin: object | None = None

    @property
    def visible(self):
        return self.decision.permissions.describe


def bind_resume(tx, ctx, use, file):
    """原交接只证明归属和续领边界。取数和本次披露分别沿原路径核权。"""
    row = tx.execute(
        """SELECT h.file_manifest, ARRAY(
            SELECT DISTINCT volume FROM service.file_attempt
            WHERE delivery_id=h.id AND confirmed_at IS NOT NULL ORDER BY volume),
            (SELECT jsonb_agg(jsonb_build_object('content_id',content_id,'input_scope',input_scope))
             FROM service.delivery_input i WHERE i.delivery_id=h.id AND i.input_scope ? 'evaluation'),
            EXISTS (SELECT FROM service.feedback_contract c WHERE c.delivery_id=h.id)
        FROM service.handoff h JOIN governance.audit a ON a.id=h.disclosure_id
        WHERE h.id=%s AND h.recipient=%s AND h.purpose=%s AND h.file_manifest IS NOT NULL
          AND a.identity_context=%s AND a.domain_key=%s AND a.action='disclose'""",
        (
            file.original,
            ctx.identity.response_recipient,
            ctx.purpose,
            Jsonb(asdict(ctx.identity)),
            ctx.domain,
        ),
    ).fetchone()
    if not row:
        raise Denied(use, "unknown_delivery")
    # 固定原输入不代表允许继续领取。卷边界只能在按当前条件核准导出后告知。
    if row[1] and list(file.confirmed) == row[1]:
        file.previous = row[0]
        file.agreed = row[3]
    if row[2]:
        from .service.delivery import virtual_inputs

        return ctx.with_inputs(virtual_inputs(row[2]))
    return ctx


def approve_result(
    tx: Session,
    ctx: RequestContext,
    result: ResultBasis,
    *,
    recipient: str,
    prior: Projection | None = None,
    reviewed: dict | None = None,
    file=None,
) -> Disclosure:
    """公开交接按本次投影的完整依据复核。独立发放仍须回查读取决定。"""
    if prior is None:
        plan = result.bound.plan
        return approve_disclosure(
            tx,
            ctx,
            result.read,
            recipient=recipient,
            fields=plan.projections,
            expressions=plan.expressions,
            predicate=plan.predicate,
        )
    read = result.read
    use = replace(
        prior.use,
        action="disclose",
        file=file is not None,
        resume=bool(file and (file.width or file.original)),
        positions=read.positions,
        input_positions=tuple(read.slice.positions),
    )
    processing = prior.processing
    if processing:
        ancestors = processing.ancestors
        # 成员退出与完整性证明参与资格裁定，不产生取值依赖。
        actual = {ref: set() for ref in processing.membership}
        for _, part, paths in result.source_dependencies():
            if part.submission:
                actual.setdefault(part.submission, set()).update(paths)
        proven = actual == {
            ref: grant.dependencies for ref, grant in processing.grants.items()
        }
        if processing.computed:
            proven = proven and prior.decision.dependencies == result.bound.dependencies
    else:
        ancestors = _share(tx, read)
        proven = prior.decision.dependencies == result.bound.dependencies
    if prior.ref != read.decision_ref or recipient != use.recipient or not proven:
        raise Denied(use, "input_not_proven", prior.decision.grant_id)
    # 读决定唯一固定授权、来源和条件。相同输入与输出范围只在这一交接边界复核一次。
    key = prior.ref, use.input_positions, use.positions
    same = reviewed.get(key) if reviewed is not None else None
    if same:
        decision = same.decision
    else:
        if processing:
            processing.review(tx, ctx, coordinate=True)
        decision = recheck(
            tx,
            ctx,
            use,
            prior.decision,
            ancestors,
            source_domain=processing.principal.domain if processing else None,
        )
    ref = audit_disclosure(tx, ctx, use, decision, prior.ref)
    disclosure = Disclosure(ref, decision, use, ancestors, processing)
    if reviewed is not None:
        reviewed[key] = disclosure
    return disclosure


def _share(tx, read):
    fixed = read.direct_source
    ingestion.share_origin(tx, fixed.source, fixed.binding_revision, fixed.submission)
    model = fixed.model
    return fixed.source, model.contract_revision, model.revision, model.definition_id


def approve_disclosure(
    tx: Session,
    ctx: RequestContext,
    result: ReadResult,
    *,
    recipient: str,
    fields: tuple[Path, ...],
    expressions: tuple[Path, ...],
    predicate: Predicate | None = None,
) -> Disclosure:
    """由交付用例在发放事务内传入真实来源依赖，输出别名不能替换原路径。"""
    fixed = result.direct_source
    ref = fixed.submission
    model = fixed.model
    target = Target(kind="submission", ref=ref)
    use = Use(
        "disclose",
        target,
        expand(model, fields),
        predicate,
        recipient,
        expand(model, expressions),
        positions=result.positions,
        binding_revision=fixed.binding_revision,
        input_positions=fixed.positions,
    )
    ancestors = _share(tx, result)
    decision = decide_use(tx, ctx, use, ancestors=ancestors)
    ref = record_disclosure(tx, ctx, use, decision, result.decision_ref)
    return Disclosure(ref, decision, use, ancestors)
