"""按授权范围定位副本、执行退出并核对处置凭据。处置不解除读取禁令。"""

from dataclasses import replace
from datetime import UTC, datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import model_validator

from . import ingestion, lineage, storage
from .governance import disposition
from .governance.impact import Scope, Selection
from .governance.policy import Target, Use
from .governance.records import (
    GrantError,
    audit,
    authorized_transaction,
    decide_use,
    require,
    resume_trace,
)
from .model.descriptor import Name, Spec
from .objects import ObjectUnavailable
from .service.delivery import copy_obligations


class Disposal(Spec):
    action: Literal["release", "isolate", "erase"]
    withdrawal_ref: UUID | None = None
    basis: Name

    @model_validator(mode="after")
    def scope(self) -> Self:
        if (self.action == "release") != (
            self.withdrawal_ref is None
        ) or not self.basis.strip():
            raise ValueError("release is independent of withdrawals")
        return self


class Receipt(Spec):
    receipt: UUID
    representation: UUID
    holder: str
    action: str
    positions: list[int]
    performed_at: datetime


def _scope(tx, ctx, order):
    _, _, instruction, scope = lineage.withdrawal_basis(tx, ctx, order)
    if instruction.target.kind not in (
        "submission",
        "source",
        "dataset",
        "content",
        "result",
    ):
        raise GrantError("not_found")
    return instruction.target, scope, scope != instruction.scope


def _inspect(
    tx,
    ctx,
    target,
    scope,
    order,
    binding,
    *,
    after=None,
    limit=1,
    only=None,
    widened=False,
):
    rows = storage.locate_copies(
        tx,
        ingestion.domain_of(ctx),
        target,
        scope,
        order=order,
        after=after,
        limit=limit,
        only=only,
    )
    obligations = copy_obligations(tx, rows)
    for domain in {d for domains, *_ in obligations.values() for d in domains} - {
        ctx.domain
    }:
        require(tx, replace(ctx, domain=domain), Use("trace", Target(kind="domain")))
    items = []
    for row in rows:
        ref = row["id"]
        _, active, candidates, until, pending = obligations[ref]
        now = row["cutoff"]
        holds = []
        receipts = row["receipts"] or []
        missing = set(row["positions"]) - set(row["present"])
        for receipt in receipts:
            if receipt["action"] in ("erase", "release"):
                missing.difference_update(receipt["positions"])
        original = row["layout"] == "json-file-v1"
        if original and row["present"] and binding != (row["endpoint"], row["bucket"]):
            holds.append("store_unavailable")
        if (
            row["layout"] != "jsonb-v1" and not (original and row["version"])
        ) or missing:
            holds.append("incomplete")
        if not order and row["isolated"]:
            holds.append("isolated")
        if pending:
            holds.append("transmission")
        if row["retention"] and row["retention"] > now:
            holds.append("retention")
        if until and until > now:
            holds.append("supply_retention")
        if active or candidates:
            holds.append("supply")
        if row["shared"]:
            holds.append("shared")
        limited = bool(
            scope.subject or scope.purpose or scope.path or widened or not row["owned"]
        )
        # 局部内容禁令不能拿走仍由其他版本合法借用的底层行。
        if order and target.kind in ("dataset", "content", "result") and row["shared"]:
            limited = True
        if limited:
            holds.append("restricted_scope")
        if row["active"] and (not row["valid_until"] or row["valid_until"] > now):
            holds.append("selected")
        if any(z["action"] == "release" for z in receipts):
            holds.append("released")
        action = None
        if (
            not holds
            and not order
            and scope.position is None
            and (not original or row["present"])
        ):
            action = "release"
        if order and not {"restricted_scope", "incomplete", "released"}.intersection(
            holds
        ):
            if row["isolated"] != row["present"]:
                action = "isolate"
            elif not set(holds) - {"selected"} and row["present"]:
                action = "erase"
        if row["removing_by"] and row["removing_order"] != order:
            action = None
            holds.append("pending_removal")
        items.append(
            {
                **(
                    {
                        "original": {
                            "number": row["volume"],
                            "start": row["first_member"],
                            "members": row["members"],
                            "removalPending": bool(row["removing_by"]),
                        }
                    }
                    if original
                    else {}
                ),
                "nextAction": action,
                "representation": ref,
                "holder": ctx.domain,
                "submission": row["submission_id"],
                "content": row["content_id"],
                "result": row["result_id"],
                "selected": row["active"],
                "validUntil": row["valid_until"],
                "positions": row["positions"],
                "present": row["present"],
                "isolated": row["isolated"],
                "contents": row["contents"],
                "shared": row["shared"],
                "adoptions": row["adoptions"],
                "retainUntil": row["retention"],
                "supplyUntil": until,
                "activeSupplies": active,
                "candidates": candidates,
                "pendingHandoffs": pending,
                "holds": holds,
                "receipts": receipts,
            }
        )
    return rows, items


def locate(db, ctx, limit, after, fit, *, selection=None, order=None):
    with authorized_transaction(db, ctx) as tx:
        use = Use("trace", Target(kind="domain"))
        decision = decide_use(tx, ctx, use)
        if order:
            target, scope, widened = _scope(tx, ctx, order)
            selection = Selection(target=target, scope=scope)
        else:
            target, scope = selection.target, selection.scope
            if target.kind not in (
                "submission",
                "source",
                "dataset",
                "content",
                "result",
            ):
                raise GrantError("not_found")
            _, gaps = lineage._locate(tx, ctx, selection)
            if gaps:
                raise GrantError("invalid_field_scope")
            widened = False
        start = selection.model_dump(mode="json")
        cursor = (
            resume_trace(tx, ctx, decision.grant_id, after, start, "copies", order)
            if after
            else None
        )
        rows, items = _inspect(
            tx,
            ctx,
            target,
            scope,
            order,
            db.settings.files.binding if db.settings.files else None,
            after=cursor,
            limit=limit + 1,
            widened=widened,
        )
        if not rows and after:
            raise GrantError("cursor_expired")
        page = {
            "matched": rows[0]["total"] if rows else 0,
            "items": items[:limit],
            "truncated": len(rows) > limit,
            "nextAfter": None,
            "cutoff": rows[0]["cutoff"]
            if rows
            else tx.execute("SELECT statement_timestamp()").fetchone()[0],
            "withdrawalRef": order,
            "unresolved": widened or not rows,
        }
        fit(page)
        resume = str(page["items"][-1]["representation"]) if page["truncated"] else None
        token = audit(
            tx,
            ctx,
            use,
            "allowed",
            decision.grant_id,
            restriction=order,
            selection=start,
            granularity="copies",
            resume=resume,
        )
        if resume:
            page["nextAfter"] = token
        return page


def dispose(db, ctx, ref, command, confirm, store=None):
    with authorized_transaction(db, ctx) as tx:
        domain = Target(kind="domain")
        use = Use("dispose_representation", domain)
        authority = decide_use(tx, ctx, use)
        decide_use(tx, ctx, Use("trace", domain))
        order = command.withdrawal_ref
        target, scope, widened = (
            _scope(tx, ctx, order) if order else (None, Scope(), False)
        )
        # 等已有读取结束，再核本次真实共享、保管及交接范围。
        tx.execute("SELECT FROM storage.representation WHERE id=%s FOR UPDATE", (ref,))
        rows, items = _inspect(
            tx,
            ctx,
            target,
            scope,
            order,
            store.binding if store else None,
            only=ref,
            widened=widened,
        )
        if not items:
            raise GrantError("not_found")
        item = items[0]
        action = command.action
        if action != item["nextAction"]:
            if action == "erase" and item["isolated"] != item["present"]:
                raise GrantError("isolation_required")
            if "store_unavailable" in item["holds"]:
                raise ObjectUnavailable("store_required")
            raise GrantError("copy_in_use")
        positions = item["present"]
        if action == "isolate":
            positions = sorted(set(positions) - set(item["isolated"]))
        physical_removal = "original" in item and action != "isolate"
        decision = audit(
            tx,
            ctx,
            use,
            "allowed",
            authority.grant_id,
            restriction=order,
            representation=str(ref),
            basis=command.basis,
            **({"object_route": store.route} if physical_removal else {}),
        )

        def receipt(at):
            return Receipt(
                receipt=decision,
                representation=ref,
                holder=ctx.domain,
                action=action,
                positions=positions,
                performed_at=at,
            )

        if not physical_removal:
            at = storage.dispose_representation(
                tx, ref, positions, action, decision, original="original" in item
            )
            return confirm(receipt(at))
        # 按最长的 UTC 微秒时间预检回执。实际处置时刻只在确认版本已移除后写入。
        confirm(receipt(datetime.max.replace(tzinfo=UTC)))
    row = rows[0]
    if not row["removing_by"] or row["removing_route"] != store.route:
        # 首次物理移除必须看到真实版本。空桶中的“不存在”不能证明已删除。
        store.verify(ref, row["version"], row["payload_bytes"], row["digest"])
        with db.transaction() as tx:
            storage.begin_removal(
                tx,
                ref,
                decision,
                previous=row["removing_by"],
                isolated=action == "erase",
            )
    store.remove(ref, row["version"])
    with db.transaction() as tx:
        at = storage.dispose_representation(
            tx, ref, positions, action, decision, original=True
        )
        return receipt(at)


def verify(db, ctx, order, proof, confirm):
    with authorized_transaction(db, ctx) as tx:
        domain = Target(kind="domain")
        use = Use("verify_disposition", domain)
        authority = decide_use(tx, ctx, use)
        decide_use(tx, ctx, Use("trace", domain))
        effective, _, instruction, scope = lineage.withdrawal_basis(tx, ctx, order)
        local = handoff = None
        if isinstance(proof, disposition.LocalProof):
            local = storage.disposal_evidence(tx, order, proof.receipt)
        else:
            page = lineage._history(
                tx,
                ctx,
                Selection(target=instruction.target, scope=scope),
                "inventory",
                1,
                None,
                withdrawal=order,
                delivery=proof.delivery,
            )
            if page["items"]:
                handoff = page["items"][0]
        decision = audit(tx, ctx, use, "allowed", authority.grant_id, restriction=order)
        return confirm(
            disposition.record(
                tx, order, decision, proof, effective, local=local, delivery=handoff
            )
        )
