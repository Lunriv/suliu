"""按实际依赖分别维护各个输出。无法证明局部计算等价时，重建该输出的完整范围。"""

from dataclasses import asdict

from psycopg.types.json import Jsonb

from . import derived, storage
from .computation.plan import CalculationError
from .computation.planning import plan as route_for
from .governance.policy import Target, Use
from .governance.records import Denied, decide_use
from .model.targets import Current
from .runtime import RuntimeConflict


def _rules(request, key):
    definition = request.definition
    if not definition or definition.includes:
        # 保存的修订和嵌套引用按原固定身份整体处理。
        return request.model_dump(
            mode="json", exclude={"inputs", "outputs", "independent"}
        )
    route = route_for(definition, (key,))
    return {
        "steps": [
            {
                "node": step.node.model_dump(mode="json", exclude={"ports"}),
                "port": step.port.model_dump(mode="json") if step.port else None,
            }
            for step in route.steps.values()
        ],
        "output": route.exports[key].model_dump(mode="json"),
        "requirements": [
            item.model_dump(mode="json") for item in route.requirements.values()
        ],
        "parameters": {
            name: spec.model_dump(mode="json")
            for name, spec in route.parameters.items()
        },
        "arguments": {
            name: request.parameters[name]
            for name in route.parameters
            if name in request.parameters
        },
        "consistency": request.consistency.model_dump(mode="json"),
        "combinations": [item.model_dump(mode="json") for item in request.combinations],
    }


def _tracked(call, key):
    """只跟随该端读到的动态采用，向下展开虚拟规则，固定结果和历史时点在此截止。"""
    for source in call.outlets[key].inputs:
        item = call.opened[source]
        target = item.item.target
        if isinstance(target, Current) and target.known_at is None:
            yield target
        if processing := item.prior.processing:
            for part in processing.computed:
                if part.size is None:
                    yield from _tracked(part.invocation, part.key)


def plan(tx, db, ctx, call, *, preview=None):
    from .evaluations import check_retained

    take = preview[0] if preview else call.request.outputs[0]
    target = take.adopt
    dependencies = call.paths(take.key)
    fixed = call.fixed(take.key)
    current = set(_tracked(call, take.key))
    # 与采用对同一目标的写入顺序一致，避免仅凭客户提交的历史位置推进截止。
    sources = {item.ref for item in current}
    if any(
        source.ref == target.dataset
        and (source.scope_key is None or source.scope_key == target.scope_key)
        for source in current
    ):
        raise RuntimeConflict("cyclic_maintenance")
    if preview is None:
        tx.execute(
            """SELECT id FROM storage.dataset WHERE id=ANY(%s::uuid[])
               ORDER BY id FOR NO KEY UPDATE""",
            (list(sources | {target.dataset}),),
        )
        heads = (
            storage.snapshot_heads(tx, [(ref, None) for ref in sources])
            if sources
            else {}
        )
        for source in current:
            selected = {
                head.selection
                for scope, head in heads[source.ref, None].items()
                if source.scope_key is None or scope == source.scope_key
            }
            if not source.selections or selected != set(source.selections):
                raise RuntimeConflict("input_boundary_changed")
        # 执行已经按顺序锁定全部目标。
        _, _, head, *_ = derived.destination(tx, ctx, target, lock=False)
    else:
        _, head = preview
    basis = {
        "plan": _rules(fixed, take.key),
        "virtualInputs": call.virtual_inputs(take.key),
        "tracked": sorted({str(s) for target in current for s in target.selections}),
        "output": take.model_dump(
            mode="json", exclude={"adopt": {"previous"}, "expires_at": True}
        ),
        "inputs": [
            {
                "binding": item.model_dump(mode="json"),
                "paths": [list(p) for p in sorted(dependencies[item.source])],
            }
            for item in fixed.inputs
        ],
    }
    if head:
        prior = tx.execute(
            """SELECT r.ref,o.run_id,c.id,clock_timestamp(),
                      CASE WHEN m.basis=%(basis)s THEN 'unchanged'
                           WHEN m.basis->'plan'<>%(basis)s->'plan' THEN 'changed_calculation'
                           WHEN m.basis->'output'<>%(basis)s->'output' THEN 'changed_output'
                           ELSE 'changed_inputs' END
               FROM computation.result r
               JOIN computation.maintenance m ON m.result_ref=r.ref
               JOIN runtime.run_output o ON o.result_ref=r.ref AND o.origin_run IS NULL
               JOIN runtime.run u ON u.id=o.run_id
               JOIN runtime.task t ON t.id=u.task_id
               JOIN storage.representation c ON c.content_id=%(content)s AND c.active
               WHERE r.selection_ref=%(selection)s AND o.port=%(key)s
                 AND t.identity_context=%(identity)s AND t.domain_key=%(domain)s AND t.purpose=%(purpose)s
                 AND t.scope=%(scope)s::text[] AND r.expires_at>clock_timestamp() AND r.closed_by IS NULL"""
            + (" FOR SHARE OF r" if preview is None else ""),
            {
                "content": head.content,
                "selection": head.selection,
                "key": take.key,
                "basis": Jsonb(basis),
                "identity": Jsonb(asdict(ctx.identity)),
                "domain": ctx.domain,
                "purpose": ctx.purpose,
                "scope": list(ctx.scope),
            },
        ).fetchone()
        if prior:
            ref, origin, representation, now, reason = prior
            if reason != "unchanged":
                return basis, None, reason
            try:
                # 结果领取和目标版本依附两个不同载体，两者都可用才允许跳过刷新。
                storage.verify_pin(tx, head.content, representation, now)
                check_retained(tx, db, ctx, ref)
            except (Denied, CalculationError, storage.ReadError):
                pass
            else:
                return basis, (ref, origin), reason
    return basis, None, "no_reusable_result" if head else "initial"


def preview(tx, db, ctx, call):
    """同一计算只绑定一次，按端返回实际使用的输入槽与获准说明的路径。"""
    ports = []
    heads = derived.preview_destinations(tx, ctx, call)
    for take in call.request.outputs:
        basis, prior, reason = plan(tx, db, ctx, call, preview=(take, heads[take.key]))
        inputs = []
        for slot, paths in call.paths(take.key).items():
            opened = call.opened[slot]
            address = opened.item.target
            inputs.append(
                {
                    "role": slot.role,
                    "ordinal": slot.ordinal,
                    "scopeKey": address.scope_key
                    if isinstance(address, Current)
                    else None,
                    "dynamic": isinstance(address, Current)
                    and address.known_at is None,
                    "paths": sorted(paths & opened.prior.decision.permissions.describe),
                }
            )
        ports.append(
            {
                "port": take.key,
                "dataset": take.adopt.dataset,
                "scopeKey": take.adopt.scope_key,
                "previous": take.adopt.previous,
                "action": "reuse" if prior else "recompute",
                "reason": reason,
                "inputs": inputs,
                "trackedPartitions": len(basis["tracked"]),
            }
        )
    return {"ports": ports}


def confirm(tx, request, port, ref, basis):
    take = next(output for output in request.outputs if output.key == port)
    target = take.adopt
    row = tx.execute(
        """INSERT INTO computation.maintenance(result_ref,basis)
           SELECT r.ref,%s FROM computation.result r
           JOIN storage.adoption a ON a.id=r.selection_ref
           WHERE r.ref=%s AND a.dataset_id=%s AND a.scope_key=%s
             AND a.previous_id IS NOT DISTINCT FROM %s::uuid RETURNING result_ref""",
        (Jsonb(basis), ref, target.dataset, target.scope_key or "", target.previous),
    ).fetchone()
    if not row:
        raise RuntimeConflict("adoption_unproven")


def impact(tx, db, ctx, previous, replacement=None):
    try:
        decide_use(tx, ctx, Use("inspect_work", Target(kind="domain")))
    except Denied:
        return {}
    args = tx, ctx, previous, db.settings.max_members
    result = {"impact": affected(*args)}
    if replacement:
        result["refreshed"] = affected(*args, replacement=replacement)
    return result


def affected(tx, ctx, previous, limit, *, replacement=None):
    """待更新给出最新运行。已更新要求同任务、端、目标分区曾用旧版且现用指定新版。"""
    rows = tx.execute(
        """SELECT DISTINCT ON (t.id,o.port) t.id,o.port,
                  CASE WHEN %(prior)s::text IS NULL THEN
                      (SELECT r.id FROM runtime.run r WHERE r.task_id=t.id
                       ORDER BY r.number DESC LIMIT 1)
                  ELSE u.id END
           FROM computation.result result
           JOIN computation.maintenance m ON m.result_ref=result.ref
           JOIN storage.adoption current_output ON current_output.id=result.selection_ref
           JOIN runtime.run_output o ON o.result_ref=result.ref
           JOIN runtime.run u ON u.id=o.run_id
           JOIN runtime.task t ON t.id=u.task_id
           WHERE m.basis->'tracked' ? %(tracked)s AND t.action='maintain'
             AND t.identity_context=%(identity)s AND t.domain_key=%(domain)s
             AND t.purpose=%(purpose)s AND t.scope=%(scope)s::text[]
             AND NOT EXISTS (SELECT FROM storage.adoption a WHERE a.previous_id=current_output.id)
             AND (%(prior)s::text IS NULL OR EXISTS (
                 SELECT FROM runtime.run p
                 JOIN runtime.run_output po ON po.run_id=p.id
                 JOIN computation.maintenance pm ON pm.result_ref=po.result_ref
                 JOIN computation.result pr ON pr.ref=pm.result_ref
                 JOIN storage.adoption pa ON pa.id=pr.selection_ref
                 WHERE p.task_id=t.id AND p.number<u.number AND po.port=o.port
                   AND pm.basis->'tracked' ? %(prior)s
                   AND (pa.dataset_id,pa.scope_key)=(current_output.dataset_id,current_output.scope_key)))
           ORDER BY t.id,o.port,u.number LIMIT %(limit)s""",
        {
            "tracked": str(replacement or previous),
            "prior": str(previous) if replacement else None,
            "identity": Jsonb(asdict(ctx.identity)),
            "domain": ctx.domain,
            "purpose": ctx.purpose,
            "scope": list(ctx.scope),
            "limit": limit + 1,
        },
    ).fetchall()
    return {
        "items": [
            {"taskRef": task, "runRef": run, "port": port}
            for task, port, run in rows[:limit]
        ],
        "truncated": len(rows) > limit,
    }
