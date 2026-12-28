"""按确定的目标和上游引用核验许可，记录授权、禁令与审计事实。"""

from contextlib import contextmanager
from dataclasses import asdict, replace
from uuid import UUID

from psycopg.types.json import Jsonb

from ..context import RequestContext
from ..database import Database, Session
from ..model.descriptor import Path
from .policy import Decision, Grant, Permissions, Target, Use, permits


class GrantError(Exception):
    pass


class Denied(Exception):
    def __init__(
        self, use: Use, reason: str, grant_id=None, restriction=None, *, visible=False
    ):
        super().__init__(reason)
        self.use = use
        self.reason = reason
        self.grant_id = grant_id
        self.restriction = restriction
        self.visible = visible
        self.context: RequestContext | None = None


def audit(
    tx: Session,
    ctx: RequestContext,
    use: Use,
    result: str,
    grant_id=None,
    restriction=None,
    **details,
) -> UUID:
    return tx.execute(
        """
        INSERT INTO governance.audit
            (request_ref,identity_context,domain_key,purpose,action,target,grant_id,restriction_id,result,details)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
        """,
        (
            ctx.request_ref,
            Jsonb(asdict(ctx.identity)),
            ctx.domain,
            ctx.purpose,
            use.action,
            Jsonb(use.target.model_dump(mode="json")),
            grant_id,
            restriction,
            result,
            Jsonb(details),
        ),
    ).fetchone()[0]


@contextmanager
def authorized_transaction(db: Database, ctx: RequestContext):
    try:
        with db.transaction() as tx:
            yield tx
    except Denied as failure:
        # 业务回滚后，仅把拒绝原因和原依据写入独立事务。
        with db.transaction() as tx:
            audit(
                tx,
                failure.context or ctx,
                failure.use,
                "denied",
                failure.grant_id,
                failure.restriction,
                reason=failure.reason,
                **(
                    {
                        "combination": failure.use.combination.model_dump(
                            mode="json", by_alias=True, exclude_defaults=True
                        ),
                        "validAt": failure.use.valid_at.isoformat(),
                    }
                    if failure.use.combination and failure.use.valid_at
                    else {}
                ),
                other_target=failure.use.other_target.model_dump(mode="json")
                if failure.use.other_target
                else None,
            )
        raise


_KINDS = (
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
)


def _refs(target: Target):
    return tuple(target.ref if target.kind == kind else None for kind in _KINDS)


def record_grant(
    tx: Session,
    ctx: RequestContext,
    grant: Grant,
    basis: str,
    previous: UUID | None = None,
) -> UUID:
    row = tx.execute(
        """
        INSERT INTO governance.grant_record
            (previous,organization,domain_key,subject,actor,delegation,role_key,purpose,
             definition_id,revision_id,source_id,submission_id,dataset_id,content_id,asset_id,product_id,
             computation_id,calculation_id,result_id,binding_revision,
             permissions,valid_from,valid_until,basis)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING id
        """,
        (
            previous,
            ctx.identity.organization,
            ctx.domain,
            grant.subject,
            grant.actor,
            grant.delegation,
            grant.role,
            grant.purpose,
            *_refs(grant.target),
            grant.target.binding,
            Jsonb(grant.permissions.model_dump(mode="json")),
            grant.valid_from,
            grant.valid_until,
            basis,
        ),
    ).fetchone()
    if not row:
        raise GrantError("grant_conflict")
    audit(
        tx,
        ctx,
        Use("narrow" if previous else "grant", grant.target),
        "allowed",
        row[0],
        previous=str(previous) if previous else None,
    )
    return row[0]


def get_grant(tx: Session, ctx: RequestContext, ref: UUID) -> Grant:
    row = tx.execute(
        """
        SELECT subject,actor,delegation,role_key,purpose,definition_id,revision_id,
               source_id,submission_id,dataset_id,content_id,asset_id,product_id,
               computation_id,calculation_id,result_id,binding_revision,permissions,valid_from,valid_until
        FROM governance.grant_record
        WHERE id=%s AND organization=%s AND domain_key=%s
        """,
        (ref, ctx.identity.organization, ctx.domain),
    ).fetchone()
    if not row:
        raise GrantError("not_found")
    kind, identifier = next(
        (
            (name, value)
            for name, value in zip(
                _KINDS,
                row[5:-4],
                strict=True,
            )
            if value
        ),
        ("domain", None),
    )
    return Grant(
        subject=row[0],
        actor=row[1],
        delegation=row[2],
        role=row[3],
        purpose=row[4],
        target=Target(kind=kind, ref=identifier, binding=row[-4]),
        permissions=row[-3],
        valid_from=row[-2],
        valid_until=row[-1],
    )


def close_grant(
    tx: Session, ctx: RequestContext, ref: UUID, target: Target, basis: str
) -> None:
    closed = tx.execute(
        """
        UPDATE governance.grant_record SET closed_at=clock_timestamp()
        WHERE id=%s AND organization=%s AND domain_key=%s AND closed_at IS NULL
        RETURNING id
        """,
        (ref, ctx.identity.organization, ctx.domain),
    ).fetchone()
    if not closed:
        raise GrantError("grant_conflict")
    audit(tx, ctx, Use("close", target), "allowed", ref, basis=basis)


_CONTEXT = """organization=%s AND domain_key=%s AND subject=%s AND actor=%s
          AND delegation IS NOT DISTINCT FROM %s::text AND role_key=%s AND purpose=%s
          AND closed_at IS NULL"""


def _context(ctx):
    principal = ctx.identity
    return (
        principal.organization,
        ctx.domain,
        principal.subject,
        principal.actor,
        principal.delegation,
        principal.role,
        ctx.purpose,
    )


def discovery_actions(tx: Session, ctx: RequestContext):
    """根入口只给出当前上下文的候选动作，不披露目标或代替逐目标裁定。"""
    actions, described, query, targets = tx.execute(
        """SELECT array_agg(DISTINCT op) FILTER (WHERE op IS NOT NULL),
                  bool_or(coalesce(submission_id,dataset_id,content_id) IS NOT NULL AND jsonb_array_length(permissions->'describe')>0),
                  bool_or(permissions->>'recipient'=%s AND (jsonb_array_length(permissions->'project')>0 OR jsonb_array_length(permissions->'expression')>0)),
                  jsonb_agg(jsonb_build_object('kind',CASE WHEN product_id IS NOT NULL THEN 'product'
                        WHEN asset_id IS NOT NULL THEN 'asset' ELSE 'dataset' END,
                        'ref',coalesce(dataset_id,asset_id,product_id),'keys',jsonb_path_query_array(permissions,'$.supply[*].scope_key')) ORDER BY id)
                        FILTER (WHERE op='query_supply' AND permissions->>'recipient'=%s)
           FROM governance.grant_record g
           LEFT JOIN LATERAL jsonb_array_elements_text(permissions->'actions') op
             ON op NOT IN ('submit','submit_file') OR NOT EXISTS (
                SELECT FROM governance.restriction
                WHERE field_path IS NULL AND (action IS NULL OR action IN ('submit',op)) AND """
        + _RESTRICTION_SCOPE.format(
            binding="g.binding_revision", targets="ARRAY[g.source_id]"
        )
        + ") WHERE "
        + _CONTEXT
        + """ AND valid_from<=statement_timestamp() AND statement_timestamp()<valid_until""",
        (
            ctx.identity.response_recipient,
            ctx.identity.response_recipient,
            *_restriction_context(ctx),
            *_context(ctx),
        ),
    ).fetchone()
    enabled = set(actions or ()) - {
        "export",
        "bind",
        "bind_asset",
        "list",
        "process",
        "assess",
        "verify_quality",
        "verify_identity",
        "combine",
        "issue_quality",
        "use_mapping",
        "query_supply",
    }
    if "list" in (actions or ()):
        enabled.add("catalog")
    if described:
        enabled.add("describe")
    if query:
        enabled.add("query")
    if {"analyze", "explore"} <= enabled:
        enabled.add("profile")
    else:
        enabled.discard("explore")
    if "trace" in enabled:
        enabled.add("read_withdrawal")
        if "verify_quality" in actions:
            enabled.add("inspect_changes")
    else:
        enabled.difference_update(
            {"retire", "dispose_representation", "verify_disposition", "export_lineage"}
        )
    if not {"trace", "verify_delivery", "manage_source_metadata"} <= enabled:
        enabled.discard("bind_delivery_destination")
    return enabled, targets


def visible_revisions(tx, ctx, refs):
    """按当前域和用途核查定义说明资格，不从目录列举权推定模型可见。"""
    if not refs:
        return set()
    rows = tx.execute(
        """SELECT revision_id,id,permissions,valid_until FROM governance.grant_record
        WHERE revision_id=ANY(%s::uuid[]) AND permissions->'actions' ? 'describe_revision'
        AND valid_from<=statement_timestamp() AND statement_timestamp()<valid_until AND """
        + _CONTEXT,
        (list(refs), *_context(ctx)),
    )
    candidates = [
        (
            Use("describe_revision", Target(kind="revision", ref=rev)),
            Decision(key, Permissions.model_validate(raw), end, frozenset()),
            (),
        )
        for rev, key, raw, end in rows
    ]
    return {
        use.target.ref
        for (use, _, _), decision in zip(
            candidates, catalog_decisions(tx, ctx, candidates), strict=True
        )
        if decision
    }


def catalog_grants(tx, ctx, kind=None, ref=None):
    """指定目标可独立查字段。全域发现只从当前主体的可列举对象出发。"""
    rows = tx.execute(
        """SELECT id,submission_id,dataset_id,content_id,permissions,valid_until
        FROM governance.grant_record WHERE """
        + _CONTEXT
        + """ AND valid_from<=statement_timestamp() AND statement_timestamp()<valid_until
        AND coalesce(submission_id,dataset_id,content_id) IS NOT NULL
        AND (%s::text IS NULL OR %s=CASE WHEN submission_id IS NOT NULL THEN 'source_slice'
                  WHEN dataset_id IS NOT NULL THEN 'dataset' ELSE 'content' END)
        AND CASE WHEN %s::uuid IS NULL THEN permissions->'actions' ? 'list'
                 ELSE coalesce(submission_id,dataset_id,content_id)=%s END""",
        (*_context(ctx), kind, kind, ref, ref),
    )
    return {
        (
            "source_slice" if src else "dataset" if dataset else "content",
            src or dataset or content,
        ): Decision(key, Permissions.model_validate(raw), end, frozenset())
        for key, src, dataset, content, raw, end in rows
    }


def catalog_decisions(tx, ctx, candidates):
    """批量取得禁令。按各自的模型、采用范围、来源绑定核对，与目标发现共用裁定。"""
    if not candidates:
        return
    targets = {
        ref for use, _, parents in candidates for ref in (use.target.ref, *parents)
    }
    blocks = tx.execute(
        """SELECT coalesce(source_id,submission_id,revision_id,definition_id,dataset_id,
                  content_id,computation_id,calculation_id,result_id),binding_revision,
                  id,field_path,action,member_position,content_id
           FROM governance.restriction WHERE """
        + _ACTIVE_RESTRICTIONS,
        _block_params(ctx, None, list(targets)),
    ).fetchall()
    for use, prior, parents in candidates:
        applicable = (
            row[2:]
            for row in blocks
            if (row[0] is None or row[0] == use.target.ref or row[0] in parents)
            and (row[1] is None or row[1] == use.binding_revision)
        )
        try:
            yield _decide(use, prior, _scoped_blocks(use, applicable))
        except Denied:
            yield None


def list_candidates(
    tx: Session,
    ctx: RequestContext,
    after: UUID | None,
    limit: int,
    kind="source_slice",
):
    """仅返回当前主体有列举许可的候选。上游禁令由用例补齐确定来源后裁定。"""
    column = {
        "source_slice": "submission_id",
        "dataset": "dataset_id",
        "content": "content_id",
    }[kind]
    if (
        after
        and not tx.execute(
            "SELECT 1 FROM governance.grant_record WHERE "
            + _CONTEXT
            + """
            AND id=%s AND """
            + column
            + """ IS NOT NULL AND permissions->'actions' ? 'list'
            AND valid_from<=statement_timestamp() AND statement_timestamp()<valid_until
            """,
            (*_context(ctx), after),
        ).fetchone()
    ):
        raise GrantError("cursor_expired")
    return tx.execute(
        """
        SELECT id,"""
        + column
        + """,permissions->'positions' FROM governance.grant_record WHERE """
        + _CONTEXT
        + """
        AND valid_from<=statement_timestamp() AND statement_timestamp()<valid_until
        AND """
        + column
        + """ IS NOT NULL AND permissions->'actions' ? 'list'
        AND (%s::uuid IS NULL OR id>%s) ORDER BY id LIMIT %s
        """,
        (*_context(ctx), after, after, limit),
    ).fetchall()


def listed(tx, ctx, candidates, origins):
    """候选已满足主体、期限与 list 许可，按批补查可能阻断列举的禁令。"""
    targets = {key for ref, (parents, _) in origins.items() for key in (ref, *parents)}
    blocks = tx.execute(
        """SELECT coalesce(source_id,submission_id,revision_id,definition_id,dataset_id,content_id),
               binding_revision,member_position FROM governance.restriction
          WHERE (action IS NULL OR action='list') AND field_path IS NULL AND """
        + _ACTIVE_RESTRICTIONS,
        _block_params(ctx, None, list(targets)),
    ).fetchall()
    for grant, ref, positions in candidates:
        parents, binding = origins[ref]
        if not any(
            (target is None or target == ref or target in parents)
            and (rev is None or binding == rev)
            and (pos is None or positions is None or pos in positions)
            for target, rev, pos in blocks
        ):
            yield grant, ref, parents[2]


def _applicable(tx: Session, ctx: RequestContext, use: Use):
    # 仅在最终发放事务与缩权协调。普通读取不持有授权行锁。
    query = (
        """
        SELECT id,permissions,valid_until,valid_from<=statement_timestamp()
               AND statement_timestamp()<valid_until
        FROM governance.grant_record
        WHERE """
        + _CONTEXT
        + """
          AND definition_id IS NOT DISTINCT FROM %s::uuid
          AND revision_id IS NOT DISTINCT FROM %s::uuid
          AND source_id IS NOT DISTINCT FROM %s::uuid
          AND submission_id IS NOT DISTINCT FROM %s::uuid
          AND dataset_id IS NOT DISTINCT FROM %s::uuid
          AND content_id IS NOT DISTINCT FROM %s::uuid
          AND asset_id IS NOT DISTINCT FROM %s::uuid
          AND product_id IS NOT DISTINCT FROM %s::uuid
          AND computation_id IS NOT DISTINCT FROM %s::uuid
          AND calculation_id IS NOT DISTINCT FROM %s::uuid
          AND result_id IS NOT DISTINCT FROM %s::uuid
          AND binding_revision IS NOT DISTINCT FROM %s::bigint
        """
    )
    if use.action in (
        "disclose",
        "withdraw",
        "dispose_representation",
        "verify_disposition",
        "retire",
        "adopt",
        "resolve_identity",
        "assess_quality",
        "approve_quality",
        "manage_dataset",
        "issue_quality",
        "register_dataset",
        "register_asset",
        "register_product",
        "prepare_release",
        "select_release",
        "withdraw_release",
        "manage_asset",
        "manage_product",
        "stop_calculation",
        "manage_result",
        "register_virtual",
        "revise_computation",
        "bind_asset",
    ):
        query += " FOR SHARE"
    return tx.execute(
        query,
        (
            *_context(ctx),
            *_refs(use.target),
            use.target.binding,
        ),
    ).fetchone()


def record_restriction(
    tx: Session,
    ctx: RequestContext,
    submission: UUID | None,
    *,
    basis: str,
    subject: str | None = None,
    purpose: str | None = None,
    action: str | None = None,
    path: Path | None = None,
    source: UUID | None = None,
    binding: int | None = None,
    position: int | None = None,
    dataset: UUID | None = None,
    content: UUID | None = None,
    revision: UUID | None = None,
    result: UUID | None = None,
    computation: UUID | None = None,
    calculation: UUID | None = None,
    instruction=None,
    grant_id: UUID | None = None,
) -> UUID:
    """调用方已核准指令并锁定相应来源范围。禁令独立于个别许可。"""
    if not basis:
        raise GrantError("missing_basis")
    ref = tx.execute(
        """
        INSERT INTO governance.restriction
            (organization,domain_key,submission_id,subject,purpose,action,field_path,basis,
             source_id,binding_revision,member_position,instructed_at,dataset_id,content_id,revision_id,
             result_id,computation_id,calculation_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
        """,
        (
            ctx.identity.organization,
            ctx.domain,
            submission,
            subject,
            purpose,
            action,
            list(path) if path else None,
            basis,
            source,
            binding,
            position,
            instruction.issued_at if instruction else None,
            dataset,
            content,
            revision,
            result,
            computation,
            calculation,
        ),
    ).fetchone()[0]
    if instruction:
        use = Use("withdraw", Target(kind="domain"))
    elif result or computation or calculation:
        kind = "result" if result else "computation" if computation else "calculation"
        use = Use(
            "restrict", Target(kind=kind, ref=result or computation or calculation)
        )
    elif source and binding:
        use = Use("restrict", Target(kind="source", ref=source, binding=binding))
    else:
        use = Use("restrict", Target(kind="submission", ref=submission))
    audit(
        tx,
        ctx,
        use,
        "allowed",
        grant_id,
        restriction=ref,
        **(
            {"instruction": instruction.model_dump(mode="json", by_alias=True)}
            if instruction
            else {}
        ),
    )
    return ref


def _dependencies(use: Use, p: Permissions) -> dict[str, set[Path]]:
    paths = set(use.fields) | set(use.expressions)
    required = {use.action: paths}
    if (
        use.action == "project"
        and not use.fields
        and (use.expressions or use.controls.masks)
    ):
        # 纯表达式不需要直接投影权。
        required.clear()
    if use.file:
        required["submit_file" if use.action == "submit" else "export"] = paths
        if use.resume:
            required["verify_delivery"] = paths
    if use.correction:
        required[use.correction] = paths
    if use.approve:
        required["approve_quality"] = paths
    # 完整采用、迁移和切回同样使用输入，即使没有质量规则也受读取禁令约束。
    if use.assess or use.action in ("adopt", "prepare_release", "select_release"):
        required["read"] = paths
    if use.assess:
        required["assess"] = paths
    if use.combine:
        required["combine"] = paths
    if use.action in {"read", "project", "expression", "filter", "disclose", "process"}:
        filters = {c.path for c in p.internal} | set(use.qualifiers)
        filters.update(c.path for c in use.controls.conditions)
        if use.controls.masks:
            paths = paths | {m.path for m in use.controls.masks}
            required["mask"] = {m.path for m in use.controls.masks}
        if use.predicate:
            filters.add(use.predicate.path)
        required["read"] = paths | filters
        if filters:
            required["filter"] = filters
        if use.expressions:
            required["expression"] = set(use.expressions)
        if use.recipient is not None:
            required["disclose"] = paths
        if use.action in ("project", "disclose") and use.fields:
            required["project"] = set(use.fields)
    if use.match_keys:
        # 匹配键只要求内部读权和组合资格，不提升为投影或披露字段。
        required["read"] = required["read"] | set(use.match_keys)
        required["combine"] = required["read"]
    return required


def decide_use(
    tx: Session, ctx: RequestContext, use: Use, *, ancestors: tuple[UUID, ...] = ()
) -> Decision:
    """当次动作独立核定。返回可供用例收窄的范围，禁止将决定当作下次凭据。"""
    if use.action == "combine":
        if (
            not use.combination
            or use.valid_at is None
            or use.recipient != ctx.identity.response_recipient
            or not any(
                end.domain == ctx.domain and end.revision == use.target.ref
                for end in use.combination.inputs
            )
        ):
            raise Denied(use, "combination_not_granted")
    elif use.other_target:
        raise Denied(use, "combination_not_granted")
    row = _applicable(tx, ctx, use)
    if not row:
        raise Denied(use, "no_grant", visible=use.target.kind == "domain")
    ref, raw, expires, active = row
    if not active:
        raise Denied(use, "outside_term", ref)
    permissions = Permissions.model_validate(raw)
    blocks = restrictions(tx, ctx, use, ancestors)
    return _decide(use, Decision(ref, permissions, expires, frozenset()), blocks)


def _submission_rules(tx, ctx, inputs, *, consumer=None, prior=None, lock=False):
    """本次批量取回提交许可与禁令，各项仍按自己的来源和绑定判断。"""
    refs = {use.target.ref for use, _ in inputs}
    grants = (
        """SELECT submission_id,id,"""
        + ("NULL::jsonb AS permissions" if prior else "permissions")
        + """,valid_until FROM governance.grant_record
           WHERE submission_id=ANY(%s::uuid[]) AND """
        + _CONTEXT
        + """ AND valid_from<=statement_timestamp() AND statement_timestamp()<valid_until
            ORDER BY id"""
        + (" FOR SHARE" if lock else "")
    )
    targets = refs | {ref for _, parents in inputs for ref in parents}
    contexts = [ctx]
    if consumer and consumer.identity.subject != ctx.identity.subject:
        contexts.append(consumer)
    # 同一边界一次取得许可和禁令。两组独立返回，避免按许可与禁令的乘积传输。
    rows = tx.execute(
        "WITH grants AS ("
        + grants
        + """)
           SELECT submission_id,id,permissions,valid_until,NULL,NULL,NULL,NULL FROM grants
           UNION ALL
           SELECT coalesce(source_id,submission_id,revision_id,definition_id,dataset_id,content_id,computation_id,calculation_id,result_id),
                  id,NULL,NULL,binding_revision,field_path,action,member_position
           FROM governance.restriction WHERE """
        + " OR ".join("(" + _ACTIVE_RESTRICTIONS + ")" for _ in contexts),
        (
            list(refs),
            *_context(ctx),
            *(arg for c in contexts for arg in _block_params(c, None, list(targets))),
        ),
    )
    available, blocks = {}, []
    for ref, key, raw, end, binding, path, action, position in rows:
        if end is not None:
            available[ref] = (
                key,
                None if prior else Permissions.model_validate(raw),
                end,
            )
        else:
            blocks.append((ref, binding, key, path, action, position))
    for use, parents in inputs:
        ref = use.target.ref
        applicable = [
            block
            for target, binding, *block in blocks
            if (target is None or target == ref or target in parents)
            and (binding is None or binding == use.binding_revision)
        ]
        yield use, available.get(ref), applicable


def projection_grants(tx, ctx, inputs):
    """按输入顺序返回各次独立投影当前可用的许可。某一位置被撤回只排除对应材料。"""
    for use, row, applicable in _submission_rules(tx, ctx, inputs):
        if (
            use.action != "project"
            or use.target.kind != "submission"
            or use.other_target
        ):
            raise ValueError("submission_projection_required")
        if not row:
            yield None
            continue
        key, permissions, end = row
        try:
            _decide(use, Decision(key, permissions, end, frozenset()), applicable)
        except Denied:
            yield None
        else:
            yield key


def decide_processing(
    tx: Session,
    ctx: RequestContext,
    inputs: list[tuple[Use, tuple[UUID, ...]]],
    *,
    consumer: RequestContext | None = None,
    prior: dict[UUID, Decision] | None = None,
    discover=False,
    visible=False,
) -> dict[UUID, Decision]:
    """按提交批量核权，位置、绑定、祖先始终在同一路径上匹配。"""
    decisions = {}
    for use, row, applicable in _submission_rules(
        tx,
        ctx,
        inputs,
        consumer=consumer,
        prior=prior,
        lock=not discover and not (consumer and not prior),
    ):
        ref = use.target.ref
        if not row:
            raise Denied(use, "no_grant", visible=visible)
        key, permissions, end = row
        if prior and prior[ref].grant_id != key:
            raise Denied(use, "approval_changed", prior[ref].grant_id, visible=visible)
        grant = prior[ref] if prior else Decision(key, permissions, end, frozenset())
        try:
            decision = _decide(use, grant, applicable, recheck_only=prior is not None)
        except Denied as exc:
            if consumer:
                exc.visible = visible
            raise
        if discover:
            # 仅求当前可用字段的交集。没有列举原件的权限也可发现受托能力。
            p = grant.permissions

            def allowed(
                action,
                field,
                positions=use.positions,
                blocks=applicable,
                scope=use.field_positions,
            ):
                return not any(
                    op in (None, action, "read")
                    and (
                        pos is None
                        or (
                            pos in positions
                            and (not scope or field not in scope or pos in scope[field])
                        )
                    )
                    and (not prefix or field[: len(prefix)] == tuple(prefix))
                    for _, prefix, op, pos in blocks
                )

            decision = Decision(
                grant.grant_id,
                p.model_copy(
                    update={
                        "disclose": frozenset(
                            f
                            for f in p.disclose
                            if allowed("disclose", f)
                            and allowed("process", f)
                            and (not use.combine or allowed("combine", f))
                        ),
                        "filters": tuple(
                            f for f in p.filters if allowed("filter", f.path)
                        ),
                        "masks": frozenset(
                            m
                            for m in p.masks
                            if allowed("mask", m.path)
                            and allowed("disclose", m.path)
                            and allowed("process", m.path)
                            and (not use.combine or allowed("combine", m.path))
                        ),
                        "count": p.count and allowed("disclose", ()),
                    }
                ),
                grant.expires,
                decision.dependencies,
            )
        decisions[ref] = decision
    return decisions


def _scoped_blocks(use, rows):
    # 数据集时点切面的位置不能代替各内容版内的原位置。命中后不再按结果序号过滤。
    result = []
    for block, path, action, position, content in rows:
        if content and position is not None and use.content_positions is not None:
            if position not in use.content_positions.get(content, ()):
                continue
            position = None
        result.append((block, path, action, position))
    return result


def restrictions(tx, ctx, use, ancestors):
    targets = [*ancestors, use.target.ref]
    rows = tx.execute(
        """SELECT id,field_path,action,member_position,content_id FROM governance.restriction
        WHERE """
        + _ACTIVE_RESTRICTIONS,
        _block_params(ctx, use.target.binding or use.binding_revision, targets),
    ).fetchall()
    return _scoped_blocks(use, rows)


_RESTRICTION_SCOPE = """
          organization=%s AND domain_key=ANY(%s::text[])
          AND (subject IS NULL OR subject=%s) AND (purpose IS NULL OR purpose=%s)
          AND valid_from<=statement_timestamp() AND (valid_until IS NULL OR valid_until>statement_timestamp())
          AND (binding_revision IS NULL OR {binding}::bigint IS NULL OR binding_revision={binding})
          AND (coalesce(source_id,submission_id,revision_id,definition_id,dataset_id,content_id,computation_id,calculation_id,result_id) IS NULL
               OR coalesce(source_id,submission_id,revision_id,definition_id,dataset_id,content_id,computation_id,calculation_id,result_id)=ANY({targets}::uuid[]))
"""
_ACTIVE_RESTRICTIONS = _RESTRICTION_SCOPE.format(binding="%s", targets="%s")


def _restriction_context(ctx, source_domain=None):
    domains = [ctx.domain]
    if source_domain and source_domain != ctx.domain:
        domains.append(source_domain)
    return ctx.identity.organization, domains, ctx.identity.subject, ctx.purpose


def _block_params(ctx, binding, targets, source_domain=None):
    return (*_restriction_context(ctx, source_domain), binding, binding, targets)


def port_access(tx, ctx, authority, use, parents, fields, source_domain):
    """单次端口许可已与公开契约求交，按来源坐标应用禁令。不能用它申请底层直读。"""
    p = authority.permissions
    hidden = {condition.path for condition in p.internal}
    fields = fields - hidden
    if not fields:
        raise Denied(use, "field_restricted", authority.grant_id)
    projected = Permissions(
        actions=p.actions & {"export", "verify_delivery"},
        read=fields | hidden,
        internal=p.internal,
        project=fields,
        describe=fields,
        disclose=fields,
        recipient=p.recipient,
        processor=p.processor,
        allow_partial=p.allow_partial,
        max_members=p.max_members,
    )
    blocks = restrictions(tx, replace(ctx, domain=source_domain), use, parents)
    return _decide(use, replace(authority, permissions=projected), blocks)


def recheck(
    tx: Session,
    ctx: RequestContext,
    use: Use,
    prior: Decision,
    ancestors: tuple[UUID, ...],
    *,
    source_domain=None,
) -> Decision:
    """同次交接只复核变化项。缩权关闭旧行并签发新编号，不能沿用新范围。"""
    rows = tx.execute(
        """SELECT g.id,r.id,r.field_path,r.action,r.member_position,r.content_id
        FROM (SELECT id FROM governance.grant_record WHERE id=%s AND coalesce(submission_id,dataset_id,content_id,
            asset_id,product_id,revision_id,definition_id,source_id,computation_id,calculation_id,result_id) IS NOT DISTINCT FROM %s::uuid AND """
        + _CONTEXT
        + """
              AND valid_from<=statement_timestamp() AND statement_timestamp()<valid_until FOR SHARE) g
        LEFT JOIN (SELECT id,field_path,action,member_position,content_id FROM governance.restriction
                   WHERE """
        + _ACTIVE_RESTRICTIONS
        + """) r ON true""",
        (
            prior.grant_id,
            None if prior.retained else use.target.ref,
            *_context(ctx),
            # 跨域供应复核须同时覆盖契约域与内容域。
            *_block_params(
                ctx, use.binding_revision, [*ancestors, use.target.ref], source_domain
            ),
        ),
    ).fetchall()
    if not rows:
        raise Denied(use, "approval_changed", prior.grant_id)
    return _decide(
        use,
        prior,
        _scoped_blocks(use, (row[1:] for row in rows if row[1])),
        recheck_only=True,
    )


def _decide(use, prior, blocks, *, recheck_only=False):
    ref, permissions, expires = prior.grant_id, prior.permissions, prior.expires
    # 只按本次真实输入判断成员相交。筛选、消重或限量后的输出位置不足以排除依赖。
    blocks = [
        (block, path, action, position)
        for block, path, action, position in blocks
        if position is None
        or (
            (permissions.positions is None or position in permissions.positions)
            and (use.input_positions is None or position in use.input_positions)
        )
    ]
    if (
        use.file
        and use.action == "disclose"
        and (
            "export" not in permissions.actions
            or use.resume
            and "verify_delivery" not in permissions.actions
        )
    ):
        raise Denied(use, "file_not_permitted", ref)
    required = _dependencies(use, permissions)
    paths = set().union(*required.values())
    shown = permissions.describe
    filters = permissions.filters
    listed = "list" in permissions.actions
    blocked = None
    for block, path, action, position in blocks:
        prefix = tuple(path or ())
        if action in (None, "list") and not path:
            listed = False
        if action in (None, "describe"):
            shown = frozenset(p for p in shown if p[: len(prefix)] != prefix)
        if action in (None, "filter", "read", "describe"):
            filters = tuple(c for c in filters if c.path[: len(prefix)] != prefix)
        if action is None or action in required:
            affected = paths if action is None else required[action]
            if (
                not path
                or any(
                    p[: len(prefix)] == prefix
                    and (
                        position is None
                        or not use.field_positions
                        or p not in use.field_positions
                        or position in use.field_positions[p]
                    )
                    for p in affected
                )
                or use.action == "describe"
                and not shown
            ):
                blocked = block
    visible = bool(shown or listed)
    if blocked:
        raise Denied(use, "restricted", ref, blocked, visible=visible)
    if use.action == "query_supply" and blocks:
        permissions = permissions.model_copy(
            update={
                "actions": permissions.actions - {action for _, _, action, _ in blocks}
            }
        )
    if (use.action == "discover" and visible) or use.action == "receipt":

        def available(action, field):
            return not any(
                op in (None, action)
                and (not prefix or field[: len(prefix)] == tuple(prefix))
                for _, prefix, op, _ in blocks
            )

        def readable(field):
            return available("read", field)

        enabled = all(
            readable(c.path) and available("filter", c.path)
            for c in permissions.internal
        )
        if use.action == "receipt":
            if not permits(permissions, use):
                raise Denied(use, "operation_not_granted", ref, visible=visible)
            readable_fields = frozenset(
                path for path in permissions.read if enabled and readable(path)
            )
            return Decision(
                ref,
                permissions.model_copy(
                    update={"read": readable_fields, "describe": shown}
                ),
                expires,
                frozenset(),
            )
        output = {
            p
            for p in shown & permissions.disclose
            if enabled and readable(p) and available("disclose", p)
        }
        permissions = permissions.model_copy(
            update={
                "describe": shown,
                "filters": tuple(c for c in filters if enabled and c.path in shown),
                "masks": frozenset(
                    m
                    for m in permissions.masks
                    if enabled
                    and m.path in shown
                    and readable(m.path)
                    and available("mask", m.path)
                    and available("disclose", m.path)
                ),
                "count": permissions.count
                and enabled
                and bool(permissions.read)
                and available("read", ())
                and available("disclose", ())
                and available("project", ()),
                "project": frozenset(
                    p for p in output & permissions.project if available("project", p)
                ),
                "expression": frozenset(
                    p
                    for p in output & permissions.expression
                    if available("expression", p)
                ),
                "actions": frozenset(
                    a
                    for a in permissions.actions
                    if available(a, ())
                    and not (
                        a in {"export", "verify_delivery"}
                        and any(op == a for _, _, op, _ in blocks)
                    )
                ),
            }
        )
        return replace(prior, permissions=permissions, dependencies=frozenset())
    if use.action in {"project", "disclose", "verify_result"}:
        permissions = permissions.model_copy(update={"describe": shown})
    if use.action == "describe":
        permissions = permissions.model_copy(
            update={"describe": shown, "filters": filters}
        )
    if not recheck_only and not permits(permissions, use):
        raise Denied(use, "operation_not_granted", ref, visible=visible)
    return replace(prior, permissions=permissions, dependencies=frozenset(paths))


def retained_access(tx, ctx, use, authority, fields, *, visible, count):
    """原主体的保留权限只覆盖原用途、原端和原接收方，不产生可转授许可。"""
    p = Permissions(
        actions={"verify_result", "verify_delivery", "manage_result"},
        read=fields,
        describe=fields if visible else frozenset(),
        project=fields,
        expression=fields,
        disclose=fields,
        recipient=ctx.identity.response_recipient,
        count=count,
        allow_partial=True,
    )
    return _decide(
        use,
        replace(authority, permissions=p, retained=True),
        restrictions(tx, ctx, use, ()),
    )


def resume_trace(tx, ctx, grant, after, selection, granularity, withdrawal):
    """续页只引用原审计，随授权版本过期。每页另核当前权限。"""
    row = tx.execute(
        """SELECT details->>'resume' FROM governance.audit
        WHERE id=%s AND action='trace' AND result='allowed' AND grant_id=%s
        AND identity_context=%s AND domain_key=%s AND purpose=%s
        AND restriction_id IS NOT DISTINCT FROM %s::uuid
        AND details->'selection'=%s AND details->>'granularity'=%s""",
        (
            after,
            grant,
            Jsonb(asdict(ctx.identity)),
            ctx.domain,
            ctx.purpose,
            withdrawal,
            Jsonb(selection),
            granularity,
        ),
    ).fetchone()
    if not row or not row[0]:
        raise GrantError("cursor_expired")
    return UUID(row[0])


def owns_approval(tx: Session, ctx: RequestContext, approval: UUID) -> bool:
    return (
        tx.execute(
            """
        SELECT 1 FROM governance.audit WHERE id=%s AND identity_context=%s
            AND domain_key=%s AND purpose=%s AND action='disclose'
    """,
            (approval, Jsonb(asdict(ctx.identity)), ctx.domain, ctx.purpose),
        ).fetchone()
        is not None
    )


def record_disclosure(
    tx: Session, ctx: RequestContext, use: Use, decision: Decision, read_ref: UUID
) -> UUID:
    # 换授权后须按新范围重新取数。输出只能依赖本次读到的字段和获准条件。
    evidence = tx.execute(
        """SELECT details FROM governance.audit
           WHERE id=%s AND grant_id=%s AND action='project' AND result='allowed'""",
        (read_ref, decision.grant_id),
    ).fetchone()
    if (
        not evidence
        or not set(use.fields) <= {tuple(path) for path in evidence[0]["fields"]}
        or not set(use.expressions)
        <= {
            tuple(path)
            for path in evidence[0]["fields"] + evidence[0].get("expressions", [])
        }
        or evidence[0]["predicate"] != decision.predicate_index(use)
    ):
        raise Denied(use, "input_not_proven", decision.grant_id)
    return audit_disclosure(tx, ctx, use, decision, read_ref)


def audit_disclosure(
    tx: Session, ctx: RequestContext, use: Use, decision: Decision, read_ref: UUID
) -> UUID:
    return audit(
        tx,
        ctx,
        use,
        "allowed",
        decision.grant_id,
        **({"exchange": "file"} if use.file else {}),
        recipient=use.recipient,
        read_decision=str(read_ref),
        dependencies=sorted(decision.dependencies),
    )


def require(
    tx: Session, ctx: RequestContext, use: Use, *, ancestors: tuple[UUID, ...] = ()
) -> str:
    try:
        decision = decide_use(tx, ctx, use, ancestors=ancestors)
    except Denied as failure:
        # 当跨域依赖导致回滚，拒绝记录属于实际裁定域。
        failure.context = ctx
        raise
    return str(
        audit(
            tx,
            ctx,
            use,
            "allowed",
            decision.grant_id,
            dependencies=sorted(decision.dependencies),
            recipient=use.recipient,
            **(
                {
                    "positions": use.positions,
                    "identityScope": use.identity_scope.model_dump(mode="json"),
                }
                if use.identity_scope
                else {}
            ),
        )
    )
