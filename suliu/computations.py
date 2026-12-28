"""U01 登记、修订和停止新调用。描述资格与调用资格分别决定。"""

from dataclasses import dataclass
from uuid import UUID

from . import ingestion
from .computation import catalog
from .computation.catalog import check_active
from .computation.composition import compose
from .computation.logic import Computation
from .computation.planning import Route, plan
from .computation.refs import LogicError
from .computation.relation_types import Join
from .governance.policy import Target, Use
from .governance.records import Denied, audit, decide_use, require
from .handoffs import Permit
from .model.descriptor import MappingBody
from .model.registry import DefinitionError, admit_new_use, get_revision, resolve_model


@dataclass(frozen=True)
class Resolved:
    definition: Computation
    route: Route
    permits: tuple[Permit, ...]
    revisions: tuple[UUID, ...]
    exclusives: dict[str, set]
    origins: dict[str, list[UUID]]


def _revision(tx, ctx, ref, action):
    saved = catalog.read(tx, ingestion.domain_of(ctx), ref)
    use = Use(action, Target(kind="calculation", ref=ref))
    ancestors = (saved.definition,)
    proof = Permit(ctx, use, decide_use(tx, ctx, use, ancestors=ancestors), ancestors)
    return saved, proof


def resolve(tx, ctx, body, revision, outputs, *, describe=False, register=False):
    """只展开实际所需的固定端。嵌套引用不取得上游定义正文的外发权。"""
    verified = {}
    permits = []

    def verify(ref):
        if ref not in verified:
            saved, proof = _revision(tx, ctx, ref, "call")
            if saved.stopped:
                raise DefinitionError("calculation_stopped", "revision")
            verified[ref] = (saved, proof)
            permits.append(proof)
        return verified[ref]

    if describe and not outputs:
        saved, permit = verify(revision)
        allowed = permit.decision.permissions.outputs
        outputs = tuple(
            e.key for e in saved.body.outputs if not allowed or e.key in allowed
        )

    exclusives = {key: set() for key in outputs}
    origins = {key: [] for key in outputs}
    domain = ingestion.domain_of(ctx)
    remaining = tx.settings.max_calculation_steps

    def expand(current, ref, keys, stack, exposed):
        nonlocal remaining
        if ref:
            if ref in stack:
                raise LogicError("cyclic_definition", ("revision",))
            saved, proof = verify(ref)
            for key in keys:
                for outer in exposed[key]:
                    if ref not in origins[outer]:
                        origins[outer].append(ref)
            allowed = proof.decision.permissions.outputs
            if allowed and not allowed.issuperset(keys):
                raise Denied(
                    proof.use,
                    "output_not_granted",
                    proof.decision.grant_id,
                    visible=True,
                )
            for rule in proof.decision.permissions.exclusive:
                for outlet in exposed.get(rule.output, ()):
                    exclusives[outlet].add(rule)
            current = saved.body
            stack = (*stack, ref)
        active = plan(current, keys)
        remaining -= len(active.steps)
        if remaining < 0:
            raise LogicError("plan_limit", ("nodes",))
        calls = []
        for edge in current.includes:
            if edge.slot in active.inputs:
                users = {
                    outer
                    for key in keys
                    if edge.slot in active.for_output(key)
                    for outer in exposed[key]
                }
                child = expand(
                    None, edge.revision, (edge.output,), stack, {edge.output: users}
                )
                calls.append((edge, child[1]))
        if current.includes:
            current = compose(current, active, calls)
            active = plan(current, keys)
        return current, active

    if not revision and not register:
        use = Use("evaluate", Target(kind="domain"))
        permits.append(Permit(ctx, use, decide_use(tx, ctx, use)))
    current, route = expand(
        body, revision, outputs, (), {key: {key} for key in outputs}
    )
    if register:
        if any(inc.slot not in plan(body, outputs).inputs for inc in body.includes):
            raise LogicError("unused_derived_input", ("includes",))
        pinned = set()
        for requirement in body.requirements:
            if requirement.revision and requirement.revision not in pinned:
                model = resolve_model(tx, domain, revision=requirement.revision)
                require(
                    tx,
                    ctx,
                    Use("bind", Target(kind="revision", ref=model.revision)),
                    ancestors=(model.definition_id,),
                )
                pinned.add(model.revision)
        for node in body.nodes:
            if isinstance(node, Join) and node.mapping and node.mapping not in pinned:
                rev = get_revision(tx, domain, node.mapping)
                if not rev.issued or not isinstance(rev.draft.body, MappingBody):
                    raise DefinitionError("invalid_definition", "mapping")
                require(
                    tx,
                    ctx,
                    Use("use_mapping", Target(kind="revision", ref=node.mapping)),
                    ancestors=(rev.definition_id,),
                )
                pinned.add(node.mapping)
        if pinned:
            admit_new_use(tx, "binding", *pinned)
    if not describe:
        for proof in permits:
            audit(tx, ctx, proof.use, "allowed", proof.decision.grant_id)
        check_active(tx, tuple(verified))
    return Resolved(
        current, route, tuple(permits), tuple(verified), exclusives, origins
    )


def register(tx, ctx, command, definition=None):
    if definition is None:
        use = Use("register_computation", Target(kind="domain"))
        target = {"namespace": command.namespace, "short_key": command.short_key}
    else:
        use = Use("revise_computation", Target(kind="computation", ref=definition))
        target = {"definition": definition, "previous": command.expected_revision}
    decision = require(tx, ctx, use)
    body = command.definition
    resolve(tx, ctx, body, None, tuple(e.key for e in body.outputs), register=True)
    return catalog.register(tx, ingestion.domain_of(ctx), body, decision, **target)


def stop(tx, ctx, ref, definition, basis):
    current, proof = _revision(tx, ctx, ref, "stop_calculation")
    if current.definition != definition:
        raise DefinitionError("revision_conflict", "expectedRevision")
    decision = audit(
        tx, ctx, proof.use, "allowed", proof.decision.grant_id, basis=basis
    )
    catalog.stop(tx, ref, decision)
    return current


def describe(tx, ctx, ref, *, full=False, selected=()):
    if full:
        saved, _ = _revision(tx, ctx, ref, "describe_calculation")
        return saved
    found = resolve(tx, ctx, None, ref, selected, describe=True)
    items = []
    for name, outlet in found.route.exports.items():
        route = (
            found.route
            if len(found.route.exports) == 1
            else plan(found.definition, (name,))
        )
        step = route.steps[outlet.source]
        items.append(
            {
                "key": name,
                "shape": step.shape,
                "fields": step.fields,
                "inputs": [
                    {
                        "source": src,
                        "paths": sorted({op.path for op in uses if op.path}),
                        "requirement": route.requirements.get(src),
                    }
                    for src, uses in route.inputs.items()
                ],
                "parameters": [
                    p for p in found.definition.parameters if p.key in route.parameters
                ],
            }
        )
    return {"revision": ref, "outputs": items}
