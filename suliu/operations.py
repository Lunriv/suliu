"""为工作进程和 HTTP 入口提供统一的任务授权与事务边界。"""

import hashlib
import json

from psycopg.errors import QueryCanceled

from . import operations_maintenance
from .computation.plan import CalculationError
from .database import Database
from .governance.policy import Target, Use
from .governance.records import Denied, audit, authorized_transaction, require
from .ingestion import IntakeError
from .model.registry import DefinitionError
from .objects import ObjectUnavailable
from .runtime import RuntimeConflict, work
from .runtime.accounting import (
    BudgetError,
    budget_details,
    confirm_usage,
    issue_budget,
    reserve,
    settle,
    usage,
)
from .storage import ReadError, RepresentationError

__all__ = ["BudgetError", "Operations", "reserve", "settle"]

_UNAVAILABLE = (
    Denied,
    CalculationError,
    ReadError,
    DefinitionError,
    IntakeError,
    RepresentationError,
    ObjectUnavailable,
)
_EXPECTED = (*_UNAVAILABLE, RuntimeConflict, QueryCanceled)


def _permit(tx, ctx, action):
    return require(tx, ctx, Use(action, Target(kind="domain")))


def _fingerprint(body):
    canonical = json.dumps(
        body.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).digest()


def _validate(action, request, limit, expires):
    if len(request.outputs) > limit:
        raise RuntimeConflict("output_limit")
    if any(
        take.reuse
        or take.fields
        or take.limit is not None
        or (take.expires_at and take.expires_at != expires)
        or (take.mode == "adopt") != (take.adopt is not None)
        for take in request.outputs
    ):
        raise RuntimeConflict("invalid_work_output")
    if action == "maintain":
        partitions = {
            (take.adopt.dataset, take.adopt.scope_key)
            for take in request.outputs
            if take.adopt
        }
        if len(partitions) != len(request.outputs):
            raise RuntimeConflict("independent_targets_required")


def _reason(exc):
    if isinstance(exc, Denied):
        return "authority_changed"
    if isinstance(exc, QueryCanceled):
        return "execution_timeout"
    if isinstance(exc, ObjectUnavailable):
        return "object_store_unavailable"
    return str(exc)


def _maintenance_targets(request):
    return {t.key: (t.adopt.dataset, t.adopt.scope_key) for t in request.outputs}


class Operations:
    def __init__(self, db: Database):
        self.db = db

    def budget(self, ctx, confirm, *, terms=None, ref=None):
        with authorized_transaction(self.db, ctx) as tx:
            decision = _permit(tx, ctx, "manage_budget")
            result = (
                issue_budget(tx, ctx, decision, terms, ref)
                if terms
                else budget_details(tx, ctx, ref)
            )
            return confirm(result)

    def usage(self, ctx, confirm, *, work=None, request=None, settlement=None):
        with authorized_transaction(self.db, ctx) as tx:
            decision = _permit(tx, ctx, "manage_budget")
            if settlement:
                confirm_usage(
                    tx, ctx, work, settlement.actual, settlement.basis, decision
                )
            return confirm(usage(tx, ctx, work_ref=work, request_ref=request))

    def _begin(self, tx, ctx, task, number, request, timing, decision, *, virtual=None):
        from .evaluations import prepare

        if virtual is not None:
            ctx = ctx.with_inputs(virtual)
        admitted = prepare(tx, self.db, ctx, request, replay=virtual is not None)
        fixed = admitted.fixed()
        work.begin(
            tx,
            task,
            number,
            fixed.model_dump(mode="json", by_alias=True),
            admitted.virtual_inputs(),
            [take.key for take in fixed.outputs],
            timing.expires_at,
            timing.deadline,
            decision,
        )

    def register(self, ctx, body, confirm):
        with authorized_transaction(self.db, ctx) as tx:
            decision = _permit(tx, ctx, "register_work")
            ref, created = work.register(
                tx,
                ctx,
                body.action,
                body.work_key,
                _fingerprint(body) if body.work_key else None,
                decision,
            )
            if created:
                _validate(
                    body.action,
                    body.evaluation,
                    self.db.settings.max_members,
                    body.expires_at,
                )
                self._begin(tx, ctx, ref, 1, body.evaluation, body, decision)
            else:
                _permit(tx, ctx, "inspect_work")
            return confirm(work.ticket(tx, ctx, ref)), created

    def repeat(self, ctx, task, body, confirm):
        from .evaluations import Evaluation

        with authorized_transaction(self.db, ctx) as tx:
            decision = _permit(tx, ctx, "register_work")
            action, number, spec, virtual = work.prior_run(
                tx, ctx, task, body.expected_run
            )
            prior = Evaluation.model_validate(spec)
            if action == "maintain":
                # 更换切面、筛选条件或计算修订需显式提交完整新目标及各端的预期前版。
                if not body.evaluation:
                    raise RuntimeConflict("maintenance_request_required")
                _validate(
                    action,
                    body.evaluation,
                    self.db.settings.max_members,
                    body.expires_at,
                )

                if _maintenance_targets(prior) != _maintenance_targets(body.evaluation):
                    raise RuntimeConflict("target_changed")
                request = body.evaluation
                virtual = None
            else:
                if body.evaluation or any(take.adopt for take in prior.outputs):
                    raise RuntimeConflict("fixed_replay_required")
                outputs = tuple(
                    take.model_copy(update={"expires_at": body.expires_at})
                    if take.mode == "reference"
                    else take
                    for take in prior.outputs
                )
                request = prior.model_copy(update={"outputs": outputs})
            self._begin(
                tx, ctx, task, number + 1, request, body, decision, virtual=virtual
            )
            return confirm(work.ticket(tx, ctx, task))

    def preview(self, ctx, body):
        from .evaluations import Evaluation, prepare

        with authorized_transaction(self.db, ctx) as tx:
            tx.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            _permit(tx, ctx, "register_work")
            _permit(tx, ctx, "inspect_work")
            _validate(
                body.action,
                body.evaluation,
                self.db.settings.max_members,
                body.expires_at,
            )
            if body.taskRef:
                action, _, spec, _ = work.prior_run(
                    tx, ctx, body.taskRef, body.expectedRun, preview=True
                )
                if action != "maintain" or _maintenance_targets(
                    Evaluation.model_validate(spec)
                ) != _maintenance_targets(body.evaluation):
                    raise RuntimeConflict("target_changed")
            if tx.execute(
                "SELECT least(%s::timestamptz,%s::timestamptz)<=statement_timestamp()",
                (body.expires_at, body.deadline),
            ).fetchone()[0]:
                raise RuntimeConflict("deadline_elapsed")
            call = prepare(tx, self.db, ctx, body.evaluation)
            return operations_maintenance.preview(tx, self.db, ctx, call)

    def recompute(self, ctx, run, body, confirm):
        from .computation.request import Evaluation, Take

        with authorized_transaction(self.db, ctx) as tx:
            decision = _permit(tx, ctx, "register_work")
            _permit(tx, ctx, "inspect_work")
            spec, virtual = work.confirmed_port(tx, ctx, run, body.port)
            # 原运行的确定输入和内部虚拟切面保持不变。只替换输出方式，永不写回采用。
            request = Evaluation.model_validate(spec).model_copy(
                update={
                    "outputs": (
                        Take(
                            key=body.port, mode="reference", expires_at=body.expires_at
                        ),
                    ),
                    "independent": False,
                }
            )
            task, _ = work.register(tx, ctx, "evaluate", None, None, decision)
            self._begin(tx, ctx, task, 1, request, body, decision, virtual=virtual)
            return confirm(work.ticket(tx, ctx, task))

    def history(self, ctx, task, before, limit):
        with authorized_transaction(self.db, ctx) as tx:
            _permit(tx, ctx, "inspect_work")
            return work.history(
                tx, ctx, task, before, min(limit, self.db.settings.max_members)
            )

    def resume(self, ctx, task, run, confirm):
        with authorized_transaction(self.db, ctx) as tx:
            _permit(tx, ctx, "register_work")
            current = work.ticket(tx, ctx, task, run)
            if current["status"] not in ("queued", "running", "deferred"):
                raise RuntimeConflict("run_ended")
            return confirm(current)

    def cancel(self, ctx, task, run, basis, confirm):
        with authorized_transaction(self.db, ctx) as tx:
            decision = _permit(tx, ctx, "cancel_work")
            return confirm(work.cancel(tx, ctx, task, run, basis, decision))

    def find(self, ctx, action, key):
        with authorized_transaction(self.db, ctx) as tx:
            _permit(tx, ctx, "inspect_work")
            task, _ = work.find_task(tx, ctx, action, key)
            return work.ticket(tx, ctx, task)

    def inspect(self, ctx, *, task=None, run=None, port=None):
        from .evaluations import check_retained

        with authorized_transaction(self.db, ctx) as tx:
            tx.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            _permit(tx, ctx, "inspect_work")
            detail, outputs = work.status(
                tx, ctx, task=task, run=run, selected_port=port
            )
            detail["outputs"] = []
            for key, (
                ref,
                origin,
                expires,
                selection,
                closed,
                expired,
            ) in outputs.items():
                output = {
                    "port": key,
                    "expiresAt": expires,
                    "reused": bool(origin),
                    "available": False,
                }
                if closed:
                    output["unavailableReason"] = "closed"
                elif expired:
                    output["unavailableReason"] = "expired"
                else:
                    try:
                        check_retained(tx, self.db, ctx, ref)
                    except _UNAVAILABLE:
                        output["unavailableReason"] = "unavailable"
                    else:
                        output.update(
                            resultRef=ref, selectionRef=selection, available=True
                        )
                detail["outputs"].append(output)
            return detail

    def perform(self, task, run):
        """消息只需带回任务和运行引用。恢复时重新取得原受托关系及当前许可。"""
        with self.db.transaction() as tx:
            ctx = work.restore_context(tx, task)
        while self.advance(ctx, task, run):
            pass

    def advance(self, ctx, task, run):
        """每次最多确认一个端。认领应答丢失时沿用未关账的尝试。"""
        try:
            with authorized_transaction(self.db, ctx) as tx:
                _permit(tx, ctx, "register_work")
                claim = work.claim(tx, ctx, task, run)
                if isinstance(claim, work.Deferred):
                    prior = self._reusable(tx, ctx, claim.pending)
                    return work.reuse_or_defer(tx, ctx, claim, prior)
        except Denied:
            with self.db.transaction() as tx:
                work.decline(tx, ctx, task, run)
            return False
        if not claim:
            return False
        return self._execute(ctx, claim)

    def _reusable(self, tx, ctx, claim):
        from .evaluations import Evaluation, prepare_port

        if claim.action != "maintain":
            return None
        ctx = ctx.with_inputs(claim.virtual_inputs)
        try:
            with tx.savepoint():
                request = Evaluation.model_validate(claim.specification)
                call = prepare_port(tx, self.db, ctx, request, claim.port)
                _, prior, _ = operations_maintenance.plan(tx, self.db, ctx, call)
                return prior
        except Denied:
            raise
        except _EXPECTED:
            return None

    def _execute(self, ctx, claim):
        from .evaluations import Evaluation, prepare_port, retain_in

        ctx = ctx.with_inputs(claim.virtual_inputs)
        started = False
        try:
            with self.db.transaction() as tx:
                if not work.acquire(tx, ctx, claim):
                    # 同时续做者可能已完成这一端，或仅留下交接起点。按运行现状再认领。
                    return True
                # 端内计算与采用可一起回滚，失败尝试和实际支出仍须提交。
                tx.execute("SAVEPOINT evaluate_port")
                request = Evaluation.model_validate(claim.specification)
                try:
                    _permit(tx, ctx, "register_work")
                    call = prepare_port(tx, self.db, ctx, request, claim.port)
                    basis = prior = None
                    if claim.action == "maintain":
                        basis, prior, _ = operations_maintenance.plan(
                            tx, self.db, ctx, call
                        )
                    if prior:
                        ref, origin = prior
                    else:
                        if claim.metered:
                            # 运行锁仍在主事务中。单独提交交接起点，不能跟着结果回滚，
                            # 也不能在只有一个槽位的执行池内再等待第二个槽位。
                            with Database(self.db.settings).transaction() as ledger:
                                if not work.dispatch(ledger, claim):
                                    return False
                        started = True
                        ref = retain_in(
                            tx,
                            self.db,
                            ctx,
                            call,
                            port=claim.port,
                            expires=claim.expires,
                        )
                        origin = None
                        if basis:
                            operations_maintenance.confirm(
                                tx, request, claim.port, ref, basis
                            )
                    if tx.execute(
                        "SELECT clock_timestamp()>=%s",
                        (claim.deadline or claim.expires,),
                    ).fetchone()[0]:
                        raise RuntimeConflict("deadline_elapsed")
                    return work.succeed(tx, ctx, claim, ref, origin)
                except _EXPECTED as exc:
                    tx.execute("ROLLBACK TO SAVEPOINT evaluate_port")
                    if isinstance(exc, Denied):
                        audit(
                            tx,
                            exc.context or ctx,
                            exc.use,
                            "denied",
                            exc.grant_id,
                            exc.restriction,
                            reason=exc.reason,
                        )
                    reason = _reason(exc)
                    global_stop = (
                        isinstance(exc, (QueryCanceled, ObjectUnavailable))
                        or reason == "deadline_elapsed"
                        or (isinstance(exc, Denied) and exc.use.target.kind == "domain")
                    )
                    return work.fail(
                        tx,
                        ctx,
                        claim,
                        reason,
                        started,
                        independent=request.independent and not global_stop,
                    )
        except Exception:
            # 确认原事务没有生效再记录缺陷。禁止把程序错误伪装成可重试延期。
            with self.db.transaction() as tx:
                if work.acquire(tx, ctx, claim, started=started):
                    work.fail(tx, ctx, claim, "internal_error", started)
            raise
