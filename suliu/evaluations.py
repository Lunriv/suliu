"""U03、U04、U06 计算用例。输入绑定、求值与实际交接分阶段组织。"""

from dataclasses import dataclass, field, replace
from uuid import uuid4

from . import combinations, computations, handoffs, ingestion, storage
from . import evaluation_inputs as inputs
from .access import approve_result
from .computation import engine
from .computation.plan import CalculationError
from .computation.planning import plan
from .computation.refs import InputRef, LogicError
from .computation.request import Evaluation, ResultRef, Take
from .governance.records import authorized_transaction, recheck
from .handoffs import Dispatch, prepare_evidence
from .service import calculated, delivery

__all__ = ["Evaluation", "prepare_evidence"]


@dataclass(frozen=True)
class Invocation:
    request: Evaluation
    definition: computations.Resolved
    bound: engine.Bound
    opened: dict
    clock: dict
    outlets: dict
    dependencies: dict
    links: tuple = ()

    def for_review(self, keys):
        """复核只沿实际使用的端，独立失败端不能成为另一端的发放条件。"""
        keys = set(keys)
        if keys == self.outlets.keys():
            return self
        revisions = tuple(
            dict.fromkeys(
                r for k in self.outlets if k in keys for r in self.definition.origins[k]
            )
        )
        permits = tuple(
            p
            for p in self.definition.permits
            if keys
            and (p.use.target.kind != "calculation" or p.use.target.ref in revisions)
        )
        used = {s for key in keys for s in self.outlets[key].inputs}
        return replace(
            self,
            definition=replace(self.definition, permits=permits, revisions=revisions),
            opened={k: v for k, v in self.opened.items() if k in used},
            links=tuple(link for link in self.links if keys.intersection(link.outputs)),
        )

    def review(self, tx, *, coordinate):
        """衍生产物沿原授权链检查资格，不为上游附加一次虚构的交付。"""
        for permit in self.definition.permits:
            permit.review(tx)
        for link in self.links:
            link.review(tx)
        computations.check_active(tx, self.definition.revisions)
        for item in self.opened.values():
            prior = item.prior
            if prior.processing:
                prior.processing.review(tx, item.ctx, coordinate=coordinate)
                parents = prior.processing.ancestors
            elif isinstance(item.fixed, storage.SourceSlice):
                fixed = item.fixed
                if coordinate:
                    ingestion.share_origin(
                        tx, fixed.source, fixed.binding_revision, fixed.submission
                    )
                parents = (
                    fixed.source,
                    fixed.model.contract_revision,
                    fixed.model.revision,
                    fixed.model.definition_id,
                )
            else:
                from .computation.production import check_available

                check_available(tx, (item.saved.ref,))
                item.origin.review(tx, coordinate=coordinate)
                parents = ()
            recheck(tx, item.ctx, prior.use, prior.decision, parents)

    def links_for(self, key):
        """许可、身份与对应的判定依据都随单端顺序保存，整图仍共享同一份授权。"""
        if key is None or not self.links or len(self.outlets) == 1:
            return self.links
        return sorted(
            (link for link in self.links if key in link.outputs),
            key=lambda link: link.outputs[key],
        )

    def fixed(self, key=None):
        """对单端只固化其使用的实参。未使用的输入、参数不构成复用条件。"""
        active = self.definition.route if key is None else self.outlets[key]
        return self.request.model_copy(
            update={
                "inputs": tuple(self.opened[slot].item for slot in active.inputs),
                "parameters": {
                    k: v
                    for k, v in self.request.parameters.items()
                    if k in active.parameters
                },
                "combinations": tuple(
                    dict.fromkeys(link.policy for link in self.links_for(key))
                ),
                **({"outputs": (Take(key=key),), "independent": False} if key else {}),
            }
        )

    def virtual_inputs(self, key=None):
        """单独保存动态规则的实参。重取时各分支仍指向各自的确定前态。"""
        active = self.definition.route if key is None else self.outlets[key]
        fixed = {}
        for slot in active.inputs:
            proof = self.opened[slot].prior.processing
            if proof:
                for source in proof.computed:
                    if source.size is None:
                        nested = source.invocation
                        fixed[str(source.content)] = {
                            "binding": nested.fixed(source.key).model_dump(mode="json"),
                            "inputs": nested.virtual_inputs(source.key),
                        }
        return fixed

    def paths(self, key):
        return self.dependencies[key]


def prepare(tx, db, ctx, request, *, trail=(), replay=False):
    keys = tuple(t.key for t in request.outputs)
    definition = computations.resolve(
        tx, ctx, request.definition, request.revision, keys
    )
    route = definition.route
    engine.bind_parameters(route, request.parameters)
    if set(request.parameters) - {p.key for p in definition.definition.parameters}:
        raise LogicError("unknown_parameter", ("parameters",))
    if {b.source for b in request.inputs} - set(definition.definition.inputs):
        raise LogicError("unknown_input", ("inputs",))
    opened = inputs.prepare(
        tx,
        db,
        ctx,
        route,
        request.inputs,
        recipient=ctx.identity.response_recipient,
        trail=trail,
        replay=replay,
        policy=request.consistency,
    )
    from .governance.policy import Exclusive

    for key in keys:
        for s in route.for_output(key):
            if isinstance(opened[s].item.target, ResultRef):
                definition.exclusives[key].update(
                    Exclusive.model_validate(rule)
                    for rule in opened[s].saved.evidence["exclusive"]
                )
            definition.exclusives[key].update(
                handoffs.inherited(opened[s].prior.processing)
            )
    clock = inputs.validate_times(tx, opened, request.consistency)
    outlets = {
        key: route if len(keys) == 1 else plan(definition.definition, (key,))
        for key in keys
    }
    dependencies = {
        key: inputs.paths(outlet, opened) for key, outlet in outlets.items()
    }
    links = combinations.admit(
        tx, ctx, request, definition, opened, outlets, dependencies
    )
    bound = engine.bind(
        route,
        {s: item.layout for s, item in opened.items()},
        mappings=combinations.mappings(links),
    )
    return Invocation(
        request, definition, bound, opened, clock, outlets, dependencies, links
    )


def pin_in(tx, db, ctx, request):
    return prepare(tx, db, ctx, request).fixed()


def input_dependencies(tx, db, ctx, request, *, port):
    return prepare(tx, db, ctx, request).paths(port)


@dataclass(frozen=True)
class Run:
    call: Invocation
    read: dict
    execution: engine.Execution
    reused: dict = field(default_factory=dict)

    def slots(self, key):
        if key in self.reused:
            return (self.reused[key],)
        return self.call.definition.route.for_output(key)

    def paths(self, key):
        if key in self.reused:
            slot = self.reused[key]
            return {slot: self.read[slot].opened.layout.fields}
        return self.call.paths(key)

    def actual(self, key):
        """按本次端将实参依赖收窄；隐含的成员限制同样影响此端。"""
        for slot, used in self.paths(key).items():
            item = self.read[slot]
            paths = used | (
                item.opened.prior.decision.dependencies - item.opened.layout.fields
            )
            if item.result:
                paths |= item.result.bound.condition_paths
            for part in item.parts:
                scope = part["input_scope"]
                if "paths" in scope:
                    narrowed = [
                        p
                        | {
                            "dependencies": [
                                path
                                for path in p["dependencies"]
                                if tuple(path) in paths
                            ]
                        }
                        for p in scope["paths"]
                    ]
                    scope = scope | {"paths": narrowed}
                yield slot, part | {"dependencies": sorted(paths), "input_scope": scope}

    def public_inputs(self, key):
        for slot, paths in self.paths(key).items():
            item = self.read[slot].opened
            yield {
                "source": slot,
                "target": item.item.target,
                "domain": item.ctx.domain,
                "paths": sorted(paths & item.prior.decision.permissions.describe),
            }

    def visible(self, key):
        return all(
            self.read[s].opened.prior.decision.permissions.describe.issuperset(paths)
            for s, paths in self.paths(key).items()
        )

    def can_count(self, key):
        if self.call.definition.exclusives[key]:
            return False
        for slot in self.slots(key):
            prior = self.read[slot].opened.prior
            if not prior.decision.permissions.count:
                return False
            if proof := prior.processing:
                for use, _ in proof.inputs:
                    source = proof.grants[use.target.ref].permissions
                    if (
                        not source.count
                        or source.recipient != prior.decision.permissions.recipient
                    ):
                        return False
        return True

    def proof(self, key):
        used = key in self.reused
        route = self.call.definition.route
        trace = {}
        if not used:
            outlet = route.exports[key]
            trace = {
                "source": outlet.source.model_dump(mode="json"),
                "requires": [p.model_dump(mode="json") for p in outlet.requires],
            }
            aliases = [
                {
                    "source": slot.model_dump(mode="json"),
                    "aliases": [
                        a.model_dump(mode="json")
                        for a in self.call.opened[slot].item.aliases
                    ],
                }
                for slot in self.slots(key)
                if self.call.opened[slot].item.aliases
            ]
            if aliases:
                trace["aliases"] = aliases
        return {
            **trace,
            "steps": [] if used else self.execution.explain(route, key),
            "combinations": [link.basis() for link in self.call.links_for(key)],
            "revisions": [str(v) for v in self.call.definition.origins[key]],
            "clock": self.call.clock,
            "changes": self.execution.outputs[key].evidence["changes"],
            "engine": "retained" if used else "bounded",
            "exclusive": [
                r.model_dump(mode="json") for r in self.call.definition.exclusives[key]
            ],
        }


def run(tx, db, call, ctx, *, budget=None):
    from .computation.relation_types import Budget

    budget = budget or Budget.start(db.settings)
    selected = {take.key: take.reuse for take in call.request.outputs if take.reuse}
    live = tuple(key for key in call.definition.route.exports if key not in selected)
    wanted = (
        call.definition.route
        if not selected
        else plan(call.definition.definition, live)
        if live
        else None
    )
    opened = {k: call.opened[k] for k in wanted.inputs} if wanted else {}
    reused = {}
    if selected:
        from . import materializations

        role = "result"
        while any(slot.role == role for slot in call.opened):
            role = "_" + role
        for i, (key, ref) in enumerate(selected.items()):
            slot = reused[key] = InputRef(role=role, ordinal=i)
            opened[slot] = materializations.reuse(tx, db, ctx, call, key, slot, ref)
    material = inputs.read_all(tx, opened, budget)
    bound = call.bound
    if live and selected:
        bound = engine.bind(
            wanted,
            {s: call.opened[s].layout for s in wanted.inputs},
            mappings=combinations.mappings(call.links),
        )
    execution = (
        engine.execute(
            bound,
            {s: m.members for s, m in material.items()},
            call.request.parameters,
            budget=budget,
            options=combinations.options(tx, bound.route, material, call.links),
            independent=call.request.independent,
        )
        if live
        else engine.Execution({}, {}, 0, {})
    )
    for link in call.links:
        if execution.outputs.keys() & set(link.outputs):
            link.record(tx, ctx)
    for key, slot in reused.items():
        actual = material[slot]
        saved = actual.opened.saved
        execution.outputs[key] = engine.Output(
            saved.descriptor,
            actual.members,
            saved.shape,
            {"changes": saved.evidence["changes"]},
        )
    return Run(call, material, execution, reused)


def _review(tx, run, keys):
    wanted = {s for key in keys for s in run.slots(key)}
    checks = {}
    reviewed = {}
    for slot, read in run.read.items():
        if slot not in wanted:
            continue
        local, prior = read.opened.ctx, read.opened.prior
        if read.result is None:
            check = read.opened.approve(tx, read)
        else:
            check = approve_result(
                tx,
                local,
                read.result,
                recipient=local.identity.response_recipient,
                prior=prior,
                reviewed=reviewed,
            )
        checks[slot] = (local, check)
    return checks


def _dispatch(tx, ctx, run, inline, ref):
    call = run.call
    alternatives = handoffs.choose_alternatives(
        tx, ctx, (r for key in inline for r in call.definition.exclusives[key])
    )
    approvals = _review(tx, run, inline)
    segments = [p for slot in approvals for p in run.read[slot].parts]
    ports = []
    evidence = {}
    for key, info in inline.items():
        decision = handoffs.disclosure(
            tx,
            ctx,
            "calculation",
            [approvals[s][1].ref for s in run.slots(key)],
            key=key,
        )
        sources = [
            handoffs.coordinates(p, approvals[slot][1].ref)
            for slot, p in run.actual(key)
        ]
        ports.append(
            {
                "key": key,
                "decision": str(decision),
                "supplied": calculated.offered(info),
                "sources": sources,
                "combinations": [
                    str(link.decision) for link in call.links_for(key) if link.decision
                ],
            }
        )
        evidence[key] = run.proof(key)
    basis = {"processing": "calculation", "evidence": evidence}
    decision = handoffs.disclosure(
        tx, ctx, "calculation", [port["decision"] for port in ports]
    )
    delivery.prepare_outputs(
        tx,
        ref,
        decision,
        ctx.identity.response_recipient,
        ctx.purpose,
        basis,
        calculated.summary(ports),
        segments,
        ports,
        calculation=call.request.revision,
    )
    delivery.reserve_alternatives(tx, ref, ctx.identity, alternatives)
    result_refs = tuple(
        run.read[s].opened.item.target.ref
        for s in approvals
        if isinstance(run.read[s].opened.item.target, ResultRef)
    )
    # 完整替代端由领取结果的 origin 复核，本次实算端由交接自身复核。
    fresh = call.for_review(inline.keys() - run.reused.keys())
    return Dispatch(
        tuple(approvals.values()),
        fresh.definition.permits,
        revisions=fresh.definition.revisions,
        results=result_refs,
        combinations=fresh.links,
    )


def prepare_port(tx, db, ctx, request, port):
    take = next(t for t in request.outputs if t.key == port)
    return prepare(
        tx,
        db,
        ctx,
        request.model_copy(update={"outputs": (take,), "independent": False}),
        replay=True,
    )


def retain_in(tx, db, ctx, call, *, port, expires):
    from . import materializations

    (take,) = call.request.outputs
    current = run(tx, db, call, ctx)
    return materializations.retain(
        tx, db, ctx, current, port, expires, adopt=take.adopt
    )


def check_retained(tx, db, ctx, ref):
    from . import materializations

    materializations.accessible(tx, db, ctx, ref)


def _provide(tx, db, ctx, current, take):
    key = take.key
    restricted = take.mode != "inline" and current.call.definition.exclusives[key]
    counts = current.can_count(key)
    info = calculated.present(
        take,
        current.execution.outputs[key],
        explain=current.visible(key) and not restricted,
        statistics=counts,
        reused=bool(take.reuse),
        inputs=current.public_inputs(key),
    )
    # 行内响应的 members 只计实际发送行，未发送的结果须独立具备统计资格。
    if take.mode != "inline" and not counts:
        info.pop("members")
    if take.mode == "reference" and take.reuse:
        result = current.read[current.reused[key]].opened
        result.review(tx, coordinate=True)
        info.update(
            resultRef=take.reuse,
            expiresAt=result.saved.expires,
        )
    elif take.mode != "inline":
        from . import materializations

        info.update(materializations.save(tx, db, ctx, current, take))
    return info


def deliver(db, ctx, request, render, *, journal=None):
    with authorized_transaction(db, ctx) as tx:
        call = prepare(tx, db, ctx, request)
        current = run(tx, db, call, ctx)
        inline = {}
        outputs = []
        failures = [
            {"key": k, "reason": e.code} for k, e in current.execution.failures.items()
        ]
        for take in request.outputs:
            key = take.key
            if key in current.execution.failures:
                continue
            if request.independent:
                try:
                    with tx.savepoint():
                        info = _provide(tx, db, ctx, current, take)
                except (storage.ReadError, CalculationError) as exc:
                    failures.append({"key": key, "reason": str(exc)})
                    continue
            else:
                info = _provide(tx, db, ctx, current, take)
            if take.mode == "inline":
                inline[key] = info
            outputs.append(info)
        ref = uuid4() if inline else None
        approval = _dispatch(tx, ctx, current, inline, ref) if inline else None
        if journal:
            journal(tx, ref)
        response = render(
            {
                "revision": request.revision,
                "outputs": outputs,
                "failures": failures,
                "deliveryRef": ref,
            }
        )
        return response, ref, approval
