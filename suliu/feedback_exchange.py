"""U06 连续交换。位置是本代基准以来的正式选择次序，端口分别确认。"""

from dataclasses import asdict, dataclass
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import Field, model_validator

from . import feedback, supply
from .governance.policy import Target, Use
from .governance.records import (
    Denied,
    authorized_transaction,
    decide_use,
    recheck,
    require,
)
from .model.descriptor import Spec
from .runtime import RuntimeConflict
from .service import releases

_SUBSCRIBE = Use("subscribe", Target(kind="domain"))
_REVIEW = Use("review_feedback", Target(kind="domain"))
GAP_LIMIT = 32


class Feed(Spec):
    inputs: tuple[supply.SupplyInput, ...] = Field(min_length=1)
    projection: tuple[supply.Projection, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def contract(self):
        supply.validate_slots(self.inputs, self.projection)
        if len({item.port for item in self.inputs}) != len(self.inputs):
            raise ValueError("one_partition_per_port")
        return self

    def partition(self, key):
        for item in self.inputs:
            if item.port == key:
                projections = tuple(
                    p
                    for p in self.projection
                    if (p.role, p.ordinal) == (item.role, item.ordinal)
                )
                return item, projections
        raise RuntimeConflict("not_found")


def _identity(ctx):
    return (
        Jsonb(asdict(ctx.identity)),
        ctx.domain,
        ctx.purpose,
        list(ctx.scope),
        ctx.identity.response_recipient,
    )


def _check_plan(db, ctx, plan):
    target = plan.inputs[0].target
    ports, actions = supply.describe(db, ctx, target)
    offered = {port["input"].port: port for port in ports}
    if "verify_delivery" not in actions:
        raise Denied(_SUBSCRIBE, "unknown_delivery")
    for item in plan.inputs:
        port = offered.get(item.port)
        _, projection = plan.partition(item.port)
        if not port or any(field.path not in port["project"] for field in projection):
            raise Denied(_SUBSCRIBE, "field_restricted")
        if item.selection != port["input"].selection:
            raise RuntimeConflict("selection_conflict")


@dataclass(frozen=True)
class Subscription:
    ref: UUID
    generation: int
    plan: Feed
    status: str
    terms: feedback.Terms | None
    terms_decision: UUID | None


def _get(tx, ctx, ref, *, generation=None, change=False):
    row = tx.execute(
        """SELECT status,ends_at<=clock_timestamp(),terms,terms_decision
           FROM service.subscription
           WHERE id=%s AND identity_context=%s AND domain_key=%s AND purpose=%s
             AND scope=%s::text[] AND recipient=%s"""
        + (" FOR UPDATE" if change else " FOR SHARE"),
        (ref, *_identity(ctx)),
    ).fetchone()
    if not row:
        raise RuntimeConflict("not_found")
    status, expired, terms, terms_decision = row
    base = tx.execute(
        """SELECT generation,plan FROM service.subscription_base
           WHERE subscription_id=%s AND (%s::bigint IS NULL OR generation=%s)
           ORDER BY generation DESC LIMIT 1""",
        (ref, generation, generation),
    ).fetchone()
    if not base:
        raise RuntimeConflict("not_found")
    if expired and status != "ended":
        status = "expired"
    return Subscription(
        ref,
        base[0],
        Feed.model_validate(base[1]),
        status,
        feedback.Terms.model_validate(terms) if terms else None,
        terms_decision,
    )


def _verify_access(tx, ctx, sub):
    target = sub.plan.inputs[0].target
    decide_use(
        tx, ctx, Use("verify_delivery", Target(kind=target.kind, ref=target.ref))
    )


def _active(tx, ctx, ref, generation):
    decide_use(tx, ctx, _SUBSCRIBE)
    sub = _get(tx, ctx, ref)
    if sub.generation != generation:
        raise RuntimeConflict("generation_conflict")
    if sub.status != "active":
        raise RuntimeConflict("subscription_" + sub.status)
    _verify_access(tx, ctx, sub)
    if sub.terms:
        decide_use(tx, ctx, _REVIEW)
        feedback.require_binding(tx, ctx, sub.terms)
    return sub


def _query(tx, ctx, inputs):
    first = inputs[0]
    use = Use(
        "query_supply",
        Target(kind=first.target.kind, ref=first.target.ref),
        recipient=ctx.identity.response_recipient,
    )
    grant = decide_use(tx, ctx, use)
    recheck(tx, ctx, use, grant, ())
    scope = tx.execute(
        "SELECT scope_key FROM service.selection WHERE id=%s", (first.selection,)
    ).fetchone()
    allowed = {
        p.port for p in grant.permissions.supply if scope and p.scope_key == scope[0]
    }
    if any(item.port not in allowed for item in inputs):
        raise Denied(use, "supply_unavailable")


def _new_base(tx, ctx, ref, generation, plan, decision):
    item = plan.inputs[0]
    _query(tx, ctx, plan.inputs)
    if not releases.can_send(tx, item.selection, False):
        raise RuntimeConflict("selection_conflict")
    # 位置按正式选择推进。虚拟端的输入可在选择不变时变化，只核对本次订阅的端口。
    inserted = tx.execute(
        """INSERT INTO service.subscription_base
             (subscription_id,generation,selection_id,plan,decision_id)
           SELECT %s,%s,s.id,%s,%s FROM service.selection s
           WHERE s.id=%s AND NOT EXISTS (
               SELECT FROM service.release_item i
               JOIN storage.revision v ON v.id=i.content_id
               WHERE i.release_id=s.release_id AND i.port=ANY(%s::text[])
                 AND v.virtual_calculation IS NOT NULL
           )""",
        (
            ref,
            generation,
            Jsonb(plan.model_dump(mode="json", by_alias=True)),
            decision,
            item.selection,
            [slot.port for slot in plan.inputs],
        ),
    )
    if not inserted.rowcount:
        raise RuntimeConflict("fixed_content_required")


def _status(sub):
    return {
        "subscriptionRef": sub.ref,
        "generation": sub.generation,
        "baselineRef": sub.plan.inputs[0].selection,
        "status": sub.status,
        "partitions": [],
    }


def _partition(key, end, verified, start, limit):
    """连续边界从零计算。两种缺口按同一个位置续查，不能分别截断后跳过另一种。"""

    def first_missing(level):
        return next((n for n in range(end) if level not in verified.get(n, ())), end)

    result = {
        "partition": key,
        "firstChange": 1,
        "nextRead": end,
        "nextReceipt": first_missing("L1"),
        "nextUse": first_missing("L2"),
        "receiptGaps": [],
        "useGaps": [],
    }
    count = 0
    for n in range(start, end):
        levels = verified.get(n, ())
        if "L1" in levels and "L2" in levels:
            continue
        if count == limit:
            result["nextGap"] = n
            break
        if "L1" not in levels:
            result["receiptGaps"].append(n)
        if "L2" not in levels:
            result["useGaps"].append(n)
        count += 1
    return result


def _positions(tx, ctx, sub, *, partition=None, start=0, limit=GAP_LIMIT):
    _verify_access(tx, ctx, sub)
    if partition is not None:
        sub.plan.partition(partition)
    report = _status(sub)
    try:
        decide_use(tx, ctx, _REVIEW)
    except Denied:
        review = False
    else:
        review = True
    # 实发按位置合并重领。只有带材料的交付需要逐次核证，包括事后补登的回传。
    batches = tx.execute(
        """SELECT partition_key,range_agg(int8range(position,position,'[]')),
                  jsonb_object_agg(delivery_id,position) FILTER (WHERE %s AND EXISTS (
                      SELECT FROM service.receipt r WHERE r.delivery_id=p.delivery_id))
           FROM service.exchange_progress p
           WHERE subscription_id=%s AND generation=%s
             AND (%s::text IS NULL OR partition_key=%s)
           GROUP BY partition_key""",
        (review, sub.ref, sub.generation, partition, partition),
    ).fetchall()
    ends, evidence = {}, {}
    for key, spans, deliveries in batches:
        ends[key] = spans[0].upper if spans[0].lower == 0 else 0
        for delivery, position in (deliveries or {}).items():
            evidence[UUID(delivery)] = key, position
    progress = {
        item.port: {}
        for item in sub.plan.inputs
        if partition is None or item.port == partition
    }
    if evidence:
        for delivery, levels in feedback.verified_levels(
            tx, ctx, list(evidence)
        ).items():
            key, position = evidence[delivery]
            progress[key].setdefault(position, set()).update(levels)
    for key, rows in progress.items():
        report["partitions"].append(
            _partition(key, ends.get(key, 0), rows, start, limit)
        )
    return report


def subscribe(db, ctx, plan, ends, terms, confirm):
    _check_plan(db, ctx, plan)
    with authorized_transaction(db, ctx) as tx:
        decision = require(tx, ctx, _SUBSCRIBE)
        terms_decision = None
        if terms:
            terms_decision = require(tx, ctx, _REVIEW)
            feedback.validate_terms(tx, ctx, terms)
        row = tx.execute(
            """INSERT INTO service.subscription
                 (identity_context,domain_key,purpose,scope,recipient,terms,terms_decision,ends_at,decision_id)
               SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s WHERE %s::timestamptz>clock_timestamp()
               RETURNING id""",
            (
                *_identity(ctx),
                Jsonb(terms.model_dump(mode="json")) if terms else None,
                terms_decision,
                ends,
                decision,
                ends,
            ),
        ).fetchone()
        if not row:
            raise RuntimeConflict("deadline_elapsed")
        ref = row[0]
        _new_base(tx, ctx, ref, 1, plan, decision)
        return confirm(_positions(tx, ctx, _get(tx, ctx, ref)))


def inspect(db, ctx, ref, generation=None, *, partition=None, start=0, limit=GAP_LIMIT):
    with authorized_transaction(db, ctx) as tx:
        require(tx, ctx, _SUBSCRIBE)
        sub = _get(tx, ctx, ref, generation=generation)
        return _positions(tx, ctx, sub, partition=partition, start=start, limit=limit)


def change(db, ctx, ref, body, confirm):
    if body.plan:
        _check_plan(db, ctx, body.plan)
    with authorized_transaction(db, ctx) as tx:
        decision = require(tx, ctx, _SUBSCRIBE)
        sub = _get(tx, ctx, ref, change=True)
        if sub.generation != body.generation:
            raise RuntimeConflict("generation_conflict")
        if sub.status not in ("active", "paused"):
            raise RuntimeConflict("subscription_" + sub.status)
        generation = sub.generation
        if body.action == "rebase":
            if body.plan.inputs[0].target != sub.plan.inputs[0].target:
                raise RuntimeConflict("target_changed")
            generation += 1
            _new_base(tx, ctx, ref, generation, body.plan, decision)
        else:
            transitions = {
                ("active", "pause"): "paused",
                ("paused", "resume"): "active",
                ("active", "end"): "ended",
                ("paused", "end"): "ended",
            }
            status = transitions.get((sub.status, body.action))
            if not status:
                raise RuntimeConflict("subscription_conflict")
            tx.execute(
                "UPDATE service.subscription SET status=%s WHERE id=%s", (status, ref)
            )
        tx.execute(
            """INSERT INTO service.subscription_change
                 (decision_id,subscription_id,generation,action,basis)
               VALUES (%s,%s,%s,%s,%s)""",
            (decision, ref, generation, body.action, body.basis),
        )
        current = _get(tx, ctx, ref)
        # 暂停和终止不等待核证历史，也不依赖目标仍可查证。
        if body.action in ("pause", "end"):
            return confirm(_status(current))
        return confirm(_positions(tx, ctx, current))


def _selection(tx, ctx, sub, partition, position):
    item, _ = sub.plan.partition(partition)
    selected, _, _, _ = releases.head(
        tx, item.target, ctx.purpose, ctx.identity.response_recipient
    )
    if not selected:
        raise RuntimeConflict("rebase_required")
    # 核实基准和当前选择的公开端口、物理分区、模型和服务版。停供或来源重置会断开前驱。
    row = tx.execute(
        """SELECT s.number-b.number,s.previous_id FROM service.selection s
           JOIN service.selection b ON b.id=%s
           JOIN service.release r ON r.id=s.release_id
           JOIN service.release rb ON rb.id=b.release_id
           JOIN service.release_item i ON i.release_id=s.release_id AND i.port=%s
           JOIN service.release_item ib ON ib.release_id=b.release_id AND ib.port=i.port
           JOIN storage.revision v ON v.id=i.content_id AND v.virtual_calculation IS NULL
           JOIN storage.revision vb ON vb.id=ib.content_id AND vb.virtual_calculation IS NULL
           WHERE s.id=%s AND s.scope_key=b.scope_key
             AND (i.dataset_id,i.partition_key,i.model_revision)=(ib.dataset_id,ib.partition_key,ib.model_revision)
             AND r.service_version IS NOT DISTINCT FROM rb.service_version
             AND r.asset_version IS NOT DISTINCT FROM rb.asset_version""",
        (item.selection, partition, selected),
    ).fetchone()
    if not row or position < row[0]:
        raise RuntimeConflict("rebase_required")
    if position > row[0]:
        raise RuntimeConflict("no_change")
    if position == 0:
        if selected != item.selection:
            raise RuntimeConflict("rebase_required")
    elif not tx.execute(
        """SELECT p.delivery_id FROM service.exchange_progress p
           WHERE p.subscription_id=%s AND p.generation=%s AND p.partition_key=%s
             AND p.selection_id=%s AND p.position=%s LIMIT 1""",
        (sub.ref, sub.generation, partition, row[1], position - 1),
    ).fetchone():
        raise RuntimeConflict("rebase_required")
    return selected


@dataclass(frozen=True)
class Check(supply.Check):
    subscription: UUID
    generation: int

    def review(self, tx, ctx, *, prepared=False):
        super().review(tx, ctx, prepared=prepared)
        try:
            _active(tx, ctx, self.subscription, self.generation)
        except RuntimeConflict:
            raise Denied(_SUBSCRIBE, "subscription_changed") from None


def pull(db, ctx, ref, generation, partition, position, render, *, baseline=None):
    with authorized_transaction(db, ctx) as tx:
        sub = _active(tx, ctx, ref, generation)
        # 即使最终不会发数据，当前是否有新选择也只向获准的接收方显示。
        item, projection = sub.plan.partition(partition)
        _query(tx, ctx, (item,))
        base = sub.plan.inputs[0].selection
        if position == 0 and baseline != base:
            raise RuntimeConflict("baseline_conflict")
        selection = _selection(tx, ctx, sub, partition, position)
        slot = item.model_copy(update={"selection": selection})

    def journal(tx, delivery):
        active = _active(tx, ctx, ref, generation)
        if _selection(tx, ctx, active, partition, position) != selection:
            raise RuntimeConflict("selection_conflict")
        tx.execute(
            """INSERT INTO service.subscription_batch
                (delivery_id,subscription_id,generation,partition_key) VALUES (%s,%s,%s,%s)""",
            (delivery, ref, generation, partition),
        )
        if active.terms:
            count = tx.execute(
                """SELECT (output_basis->>'members')::bigint FROM service.handoff
                   WHERE id=%s AND selection_id=%s""",
                (delivery, selection),
            ).fetchone()[0]
            feedback.bind_in(
                tx, delivery, active.terms, [selection], count, active.terms_decision
            )

    response, delivery, check = supply.deliver(
        db,
        ctx,
        (slot,),
        projection,
        lambda ref, parts: render(ref, parts, base),
        journal=journal,
    )
    return (
        response,
        delivery,
        Check(
            check.selection,
            check.disclosures,
            check.mappings,
            check.pins,
            ref,
            generation,
        ),
    )


def acknowledge(db, ctx, ref, material, basis, confirm):
    with authorized_transaction(db, ctx) as tx:
        require(tx, ctx, _SUBSCRIBE)
        _get(tx, ctx, ref)
        linked = feedback.review_in(
            tx, db, ctx, material, "verify", basis, subscription=ref
        )
        generation, partition = tx.execute(
            "SELECT generation,partition_key FROM service.subscription_batch WHERE delivery_id=%s",
            (linked["deliveryRef"],),
        ).fetchone()
        sub = _get(tx, ctx, ref, generation=generation)
        return confirm(_positions(tx, ctx, sub, partition=partition))


def notification(db, ctx, target, confirm, *, event=None, basis=None):
    """按需拉取已获准的选择变更。通知的身份和发生时间来自正式选择，与数据签收无关。"""
    ports, _ = supply.describe(db, ctx, target)
    if not ports:
        raise RuntimeConflict("not_found")
    selection = ports[0]["input"].selection
    with authorized_transaction(db, ctx) as tx:
        decision = require(tx, ctx, _SUBSCRIBE)
        _query(tx, ctx, (ports[0]["input"],))
        if event and event != selection or not releases.can_send(tx, selection, False):
            raise RuntimeConflict("not_found")
        identity = Jsonb(asdict(ctx.identity))
        if event:
            tx.execute(
                """INSERT INTO service.notification_ack(selection_id,identity_context,decision_id,basis)
                   VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (event, identity, decision, basis),
            )
        occurred, ack = tx.execute(
            """SELECT s.effective_at,a.acknowledged_at FROM service.selection s
               LEFT JOIN service.notification_ack a ON a.selection_id=s.id AND a.identity_context=%s
               WHERE s.id=%s""",
            (identity, selection),
        ).fetchone()
        return confirm(
            {
                "eventId": selection,
                "occurredAt": occurred,
                "eventType": "selection_changed",
                "target": target,
                "action": "inspect_supply",
                "acknowledgedAt": ack,
            }
        )
