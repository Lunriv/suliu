"""M03 与 M04 的交接。只解析当前所需端，按实际字段与角色打开一次。"""

from dataclasses import dataclass, replace

from . import managed, storage
from .access import Projection
from .computation.plan import Bound, Input, Result
from .computation.planning import Layout, Route, actual_path, layout
from .computation.refs import LogicError
from .computation.request import Binding, Horizon, ResultRef
from .context import RequestContext
from .governance.policy import Controls
from .model.descriptor import Path, leaf_paths
from .model.targets import Content, Current, Reference
from .service import delivery
from .sources import Sources, SourceTarget, source_input


@dataclass(frozen=True)
class Demand:
    projections: tuple[Path, ...]
    expressions: tuple[Path, ...]
    keys: tuple[Path, ...]
    controls: Controls
    predicate = None


def paths(route, opened):
    """按输出端只推导一次受控实参路径，组合准入、生产、交接与后续维护共同使用。"""
    dependencies = {}
    for slot, operands in route.inputs.items():
        item = opened[slot]
        dependencies[slot] = frozenset(
            leaf
            for op in operands
            if op.path
            for actual in (actual_path(op.path, item.item.aliases),)
            for leaf in leaf_paths(item.layout.actual.field(actual).value, actual)
        )
    return dependencies


def demand(route: Route, item: Binding):
    project, expression, masks, keys, filters = {}, {}, set(), {}, {}
    for operand in route.inputs[item.source]:
        if operand.path is None:
            continue
        path = actual_path(operand.path, item.aliases)
        if operand.use == "project":
            project[path] = None
        elif operand.mask:
            masks.add(operand.mask.model_copy(update={"path": path}))
        elif operand.use == "match":
            keys[path] = None
        elif operand.predicate:
            p = operand.predicate.model_copy(update={"path": path})
            filters[p.key] = p
        else:
            expression[path] = None
    # 即使没有任何投影，计数、常量投影与纯身份关联仍使用成员资格。
    counted = any(op.use == "count" for op in route.inputs[item.source])
    controls = Controls(
        frozenset(masks),
        tuple(filters.values()),
        counted or not (project or expression or masks or keys),
    )
    return Demand(tuple(project), tuple(expression), tuple(keys), controls)


@dataclass(frozen=True)
class Opened:
    ctx: RequestContext
    item: Binding
    request: Demand
    layout: Layout
    fixed: storage.FixedSlice
    prior: Projection

    @property
    def anchors(self):
        return (
            self.item.target.selections if isinstance(self.item.target, Current) else ()
        )

    @property
    def size(self):
        return len(self.fixed.positions)

    def read(self, tx, cap, *, budget=None):
        fields = tuple(dict.fromkeys(self.layout.paths.values()))
        fixed = (
            managed.expand_values(tx, self.fixed, self.prior, budget=budget)
            if self.prior.processing
            else self.fixed
        )
        data = storage.open_read(
            tx,
            fixed,
            fields,
            cap,
            operands=True,
            max_bytes=budget.remaining_bytes
            if budget
            else tx.settings.max_calculation_bytes,
        )
        if budget:
            budget.consume_bytes(data.payload_bytes)
            budget.spend(0)
        if data.truncated:
            raise LogicError("input_limit", (self.item.source.role,))
        return data

    def entered(self, read):
        slot = self.item.source
        fixed = read.slice
        direct = isinstance(fixed, storage.SourceSlice)
        source = Input(
            slot.role,
            slot.ordinal,
            fixed.submission if direct else None,
            fixed.model.revision,
            self.layout.actual,
            None if direct else fixed.content,
        )
        hidden = frozenset(c.path for p in fixed.parts for c in p.scope.internal)
        use = self.prior.use
        bound = Bound(
            source,
            None,
            self.layout.actual,
            {"input": (*use.fields, *use.expressions)},
            hidden,
            {},
            use.controls.paths | frozenset(use.match_keys),
        )
        consumed = Result(bound, self.layout.actual, read)
        parts = delivery.processed_input(consumed)
        delivery.mark_read_positions(parts, read.positions)
        return Consumed(self, parts, read.members, read.positions, consumed)


@dataclass(frozen=True)
class Consumed:
    opened: Opened
    parts: list[dict]
    members: list[dict]
    positions: tuple[int, ...]
    result: Result | None


def prepare(
    tx,
    db,
    ctx,
    route: Route,
    bindings: tuple[Binding, ...],
    *,
    recipient,
    trail=(),
    replay=False,
    policy=None,
):
    requested = {b.source: b for b in bindings}
    extra = set(requested) - route.inputs.keys()
    if extra:
        # 不使用的已声明输入允许提交，但不能据此解析、核权或读取。
        requested = {k: v for k, v in requested.items() if k in route.inputs}
    opened = {}
    identified = {}
    approved = {}
    snapshots = {}
    if policy and policy.mode == "snapshot" and not replay:
        currents = {
            b.target for b in requested.values() if isinstance(b.target, Current)
        }
        if len(currents) > 1:
            selectors = tuple(
                dict.fromkeys((target.ref, target.known_at) for target in currents)
            )
            snapshots = storage.snapshot_heads(tx, selectors)
    for slot in route.inputs:
        if slot not in requested:
            raise LogicError("missing_input", (slot.role, slot.ordinal))
        item = requested[slot]
        local = replace(ctx, domain=item.domain or ctx.domain)
        need = demand(route, item)
        address = item.target
        if (
            not replay
            and isinstance(address, Current)
            and address.known_at is None
            and any(
                isinstance(parent, tuple)
                and parent[0] == address.ref
                and (not address.scope_key or parent[1] == address.scope_key)
                for parent in trail
            )
        ):
            raise LogicError("cyclic_reference", (slot.role,))
        if isinstance(address, ResultRef):
            from .materializations import prepare_result

            opened[slot] = prepare_result(
                tx, db, local, route, item, need, recipient, trail
            )
            continue
        target = (
            SourceTarget(address.ref) if isinstance(address, Reference) else address
        )
        identity = local.domain, target
        if identity not in identified:
            if isinstance(target, SourceTarget):
                identified[identity] = source_input(tx, local, target.ref)
            else:
                snapshot = (
                    snapshots.get((target.ref, target.known_at))
                    if isinstance(target, Current)
                    else None
                )
                identified[identity] = managed.identify(
                    tx, local, target, replay=replay, snapshot=snapshot
                )
        meta = identified[identity]
        # 身份、作用范围、真实读条件和可说明范围均相同才共享决定。
        key = identity, item.revision, need
        if key not in approved:
            approved[key] = Sources(db, local).prepare_in(
                tx,
                target,
                need,
                recipient,
                item.revision,
                match_keys=need.keys,
                controls=need.controls,
                identified=meta,
                trail=trail,
            )
        fixed, prior = approved[key]
        model = fixed.model
        actual = fixed.descriptor.model_copy(update={"coverage": fixed.coverage})
        changes = model.changes
        mapping = layout(
            route,
            slot,
            actual,
            item.aliases,
            revision=model.revision,
            append_only=bool(changes and changes.actions == {"append"}),
            stable_key=bool(
                changes and changes.identity == "source_key" and actual.key
            ),
            restricted=bool(
                prior.decision.permissions.positions is not None
                or prior.decision.permissions.internal
                or any(p.scope.internal for p in fixed.parts)
            ),
        )
        if isinstance(address, Current):
            address = address.model_copy(
                update={"selections": managed._anchors(fixed.selections)}
            )
        item = item.model_copy(update={"target": address, "revision": model.revision})
        opened[slot] = Opened(local, item, need, mapping, fixed, prior)
    return opened


def read_all(tx, opened, budget):
    cap = budget.max_rows
    unique = {item.prior.ref: item for item in opened.values()}
    if sum(x.size for x in unique.values()) > cap:
        raise LogicError("input_limit", ("inputs",))
    contents = {}
    total = 0
    for key, value in unique.items():
        data = value.read(tx, cap, budget=budget)
        total += len(data.slice.positions)
        if total > cap:
            raise LogicError("input_limit", ("inputs",))
        contents[key] = data
    result = {}
    next_ordinal = {}
    for slot, item in opened.items():
        actual = item.entered(contents[item.prior.ref])
        for i, part in enumerate(actual.parts):
            scope = part["input_scope"]
            scope["ordinal"] = slot.ordinal
            scope["segment"] = i
            scope["domain"] = item.ctx.domain
            # 交接段落号不能与下一个同角色实参碰撞。
            if i:
                nxt = next_ordinal.get(
                    slot.role, max(s.ordinal for s in opened if s.role == slot.role) + 1
                )
                if nxt > 2**63 - 1:
                    raise LogicError("segment_limit", (slot.role,))
                part["ordinal"] = nxt
                next_ordinal[slot.role] = nxt + 1
        result[slot] = actual
    return result


def validate_times(tx, opened, policy: Horizon):
    """时间证明取自实读版本和数据库时间，不能由客户端提供‘完整’标记。"""
    if policy.mode == "snapshot":
        return {"mode": "snapshot"}
    if policy.mode == "latest":
        if not opened:
            raise LogicError("latest_unproven", ("consistency",))
        for item in opened.values():
            t = item.item.target
            if not isinstance(t, Current) or t.known_at or t.valid_at:
                raise LogicError("latest_unproven", ("consistency",))
        return {"mode": "latest"}
    if not opened or any(
        x.layout.descriptor.coverage != "complete" for x in opened.values()
    ):
        raise LogicError("incomplete_input", ("consistency",))
    if policy.mode == "common":
        submissions = set()
        contents = set()
        for item in opened.values():
            target = item.item.target
            if isinstance(target, Reference):
                submissions.add(target.ref)
            elif isinstance(target, ResultRef) or item.prior.processing.computed:
                raise LogicError("common_cutoff_unproven", ("consistency",))
            else:
                if isinstance(target, Current) and (
                    target.known_at != policy.known_at
                    or target.valid_at
                    and not policy.since <= target.valid_at < policy.until
                ):
                    raise LogicError("common_cutoff_unproven", ("consistency",))
                if isinstance(target, Content):
                    contents.add(target.ref)
                # 包括参与成员资格、退出和局部修订的输入，不能只核主段时间。
                submissions.update(item.prior.processing.grants)
        if not submissions:
            raise LogicError("common_cutoff_unproven", ("consistency",))
        rows = tx.execute(
            """SELECT s.id FROM ingestion.submission s
               WHERE s.id=ANY(%s::uuid[]) AND s.received_at<=%s AND s.change IS NOT NULL
                 AND (s.change->>'valid_from')::timestamptz<=%s
                 AND ((s.change->>'valid_until') IS NULL OR (s.change->>'valid_until')::timestamptz>=%s)
                 AND %s<=statement_timestamp()
                 AND NOT EXISTS(
                     SELECT FROM unnest(%s::uuid[]) versions(id) WHERE NOT EXISTS (
                         SELECT FROM storage.adoption a WHERE a.revision_id=versions.id AND a.effective_at<=%s))""",
            (
                list(submissions),
                policy.known_at,
                policy.since,
                policy.until,
                policy.known_at,
                list(contents),
                policy.known_at,
            ),
        ).fetchall()
        if len(rows) != len(submissions):
            raise LogicError("common_cutoff_unproven", ("consistency",))
        return policy.model_dump(mode="json", by_alias=True, exclude_none=True)
    targets = [x.item.target for x in opened.values()]
    chosen = {s for x in opened.values() for s in x.anchors}
    sources = {t.ref for t in targets if isinstance(t, Reference)}
    if not all(isinstance(t, (Current, Reference)) for t in targets) or any(
        isinstance(t, Current) and t.valid_at for t in targets
    ):
        raise LogicError("age_unproven", ("consistency",))
    now, first, last = tx.execute(
        """SELECT statement_timestamp(),min(t),max(t) FROM (
              SELECT received_at t FROM ingestion.submission WHERE id=ANY(%s::uuid[]) UNION ALL
              SELECT effective_at FROM storage.adoption WHERE id=ANY(%s::uuid[])
           ) facts""",
        (list(sources), list(chosen)),
    ).fetchone()
    if (
        not first
        or (now - first).total_seconds() > policy.max_age_seconds
        or (last - first).total_seconds() > policy.max_skew_seconds
    ):
        raise LogicError("age_unproven", ("consistency",))
    return {
        "mode": "bounded",
        "earliest": first.isoformat(),
        "latest": last.isoformat(),
        "observedAt": now.isoformat(),
    }
