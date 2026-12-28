"""U03 多输入准入。同一组合两端各自签发，M04 只获得本次需要的映射与判断。"""

from dataclasses import dataclass, field, replace
from uuid import UUID

from psycopg.types.json import Jsonb

from . import ingestion, storage
from .computation.interactions import member_source, required
from .computation.planning import actual_path
from .computation.refs import LogicError, PortRef
from .computation.relation_types import Aggregate, Join
from .governance.identity import link_snapshot
from .governance.policy import IdentityScope, Target, Use
from .governance.records import Denied, audit, decide_use
from .handoffs import Permit
from .model.comparison import Operation
from .model.descriptor import MappingBody, leaf_paths
from .model.mapping import MappingRequest, resolve_mapping
from .model.registry import admit_new_use, get_revision
from .model.targets import Current


def _forbid():
    raise Denied(
        Use("evaluate", Target(kind="domain")), "combination_required", visible=True
    )


def _permit(tx, ctx, use, parents=()):
    try:
        return Permit(ctx, use, decide_use(tx, ctx, use, ancestors=parents), parents)
    except Denied as err:
        err.context = ctx
        raise


def _mapping(tx, ctx, term, at, opened, node):
    a, b = term.inputs
    if not term.mapping:
        if (a.domain, a.revision, a.keys) != (
            b.domain,
            b.revision,
            b.keys,
        ) or term.conversions:
            raise LogicError("mapping_required", (node.key, "mapping"))
        return None
    saved = get_revision(tx, ingestion.domain_of(ctx), term.mapping)
    if not saved.issued or not isinstance(saved.draft.body, MappingBody):
        raise LogicError("mapping_required", (node.key, "mapping"))
    admit_new_use(tx, "adoption", term.mapping)
    models = [
        fixed.fixed.model
        if end.revision == fixed.fixed.model.contract_revision
        else replace(fixed.fixed.model, contract_revision=None)
        for end, fixed in zip(term.inputs, opened, strict=True)
    ]
    request = MappingRequest(
        revisions=(term.mapping,),
        writer_domain=a.domain,
        reader_domain=b.domain,
        writer_role=a.role,
        reader_role=b.role,
        target_grain=term.target_grain,
        scope_key=term.scope_key,
        valid_at=at,
    )
    resolution = resolve_mapping(
        *models,
        request,
        tuple(Operation(action="equality", path=p) for p in a.keys),
        ctx.purpose,
        {term.mapping: saved.draft.body},
    )
    if (
        resolution.status != "resolved"
        or tuple(f.target for f in resolution.fields) != b.keys
    ):
        raise LogicError("mapping_unresolved", (node.key, "mapping"))
    if "grain_alignment" in resolution.requirements:
        raise LogicError("grain_alignment_required", (node.key, "mapping"))
    expected = {r.conversion_rule for r in resolution.fields if r.conversion_rule}
    if expected != {item.rule for item in term.conversions}:
        raise LogicError("conversion_required", (node.key, "on"))
    # 已按源模型核对方向和语义，M04 按节点当前的局部字段名绑定。
    return resolution.model_copy(
        update={
            "fields": tuple(
                item.model_copy(
                    update={
                        "operation": Operation(action="equality", path=pair.left),
                        "target": pair.right,
                    }
                )
                for item, pair in zip(resolution.fields, node.on, strict=True)
            )
        }
    )


def _occurrences(item):
    fixed = item.fixed
    if not isinstance(fixed, (storage.SourceSlice, storage.CompositeSlice)) or any(
        not part.submission for part in fixed.parts
    ):
        raise LogicError("member_identity_required", (item.item.source.role,))
    # 主段给出成员身份。为个别列补值、换物理副本时，原成员并未改变。
    return {
        logical: (part.submission, position)
        for positions, part in storage.segments(fixed)
        for logical, position in zip(positions, part.positions, strict=True)
    }


def _submissions(positions):
    result = {}
    for submission, position in positions.values():
        result.setdefault(submission, []).append(position)
    return result


@dataclass
class Identities:
    sides: tuple
    facts: dict
    when: tuple
    snapshot: dict
    source_sides: tuple = ()
    consulted: dict = field(default_factory=dict)
    affected: set = field(default_factory=set)

    def judgment(self, a, b):
        pair = (a, b)
        self.affected.update(pair[i] for i in self.source_sides or (0, 1))
        if self.source_sides:
            # 声明按来源对象比较时，已批准的键相等仍是必要条件。两端无需现实实体判断。
            return (
                True
                if all(
                    self.facts.get(pair[i], (None, None, False))[2]
                    for i in self.source_sides
                )
                else None
            )
        a, b = self.facts.get(a), self.facts.get(b)
        if not (a and b) or a[1] == b[1] or not (a[2] and b[2]):
            return None
        pair = tuple(sorted((a[0], b[0])))
        self.consulted[pair] = state = self.snapshot.get(pair)
        if not state or state[1] not in ("same", "different"):
            return None
        return state[1] == "same"

    def scoped(self, left, right):
        a, b = (
            [side[pos] for pos in positions]
            for side, positions in zip(self.sides, (left, right), strict=True)
        )
        index = self

        class Pairs:
            def get(self, where):
                i, j = where
                return index.judgment(a[i], b[j])

        return Pairs()

    def sources(self):
        return [
            [str(ref), pos, *self._status((ref, pos))]
            for ref, pos in sorted(self.affected)
        ]

    def _status(self, occurrence):
        fact = self.facts.get(occurrence)
        return (fact[0], fact[2]) if fact else (None, False)

    def restore(self, records):
        for ref, pos, rev, valid in records:
            item = UUID(ref), pos
            if self._status(item) != (rev, valid):
                raise Denied(Use("retain", Target(kind="domain")), "identity_changed")
            self.affected.add(item)

    def evidence(self):
        return [
            [a, b, list(status) if status else None]
            for (a, b), status in sorted(self.consulted.items())
        ]

    def review(self, tx):
        if self.affected:
            _, _, at, known_at = self.when
            checked = ingestion.source_facts(
                tx, self.affected, at, None, at_point=True, known_at=known_at
            )
            if any(checked.get(p) != self.facts.get(p) for p in self.affected):
                raise Denied(
                    Use("combine", Target(kind="domain")),
                    "identity_changed",
                    visible=True,
                )
        if not self.consulted:
            return
        left, right = zip(*self.consulted, strict=True)
        current = link_snapshot(tx, set(left), set(right), *self.when)
        if any(current.get(pair) != prior for pair, prior in self.consulted.items()):
            raise Denied(
                Use("combine", Target(kind="domain")), "identity_changed", visible=True
            )


def _identities(tx, ctx, items, scope, at, known_at, permits, mapped):
    sides = tuple(_occurrences(item) for item in items)
    when = (ctx.purpose, scope, at, known_at)
    if (
        mapped
        and "source_identity" in mapped.requirements
        and "identity_link" not in mapped.requirements
    ):
        if not mapped.fields:
            raise LogicError("unproven_match_key", ("identity",))
        needed = tuple(
            i
            for i, end in enumerate((mapped.writer, mapped.reader))
            if end.identity == "source_object"
        )
        occurrences = {x for i in needed for x in sides[i].values()}
        facts = (
            ingestion.source_facts(
                tx, occurrences, at, None, at_point=True, known_at=known_at
            )
            if occurrences
            else {}
        )
        return Identities(sides, facts, when, {}, needed)
    groups = tuple(_submissions(side) for side in sides)
    for i, source in enumerate(groups):
        local = items[i].ctx
        peers = groups[1 - i]
        if len(source) * len(peers) > tx.settings.max_calculation_steps:
            raise LogicError("plan_limit", ("identity",))
        if not source or not peers:
            continue
        origins = ingestion.submission_origins(
            tx, ingestion.domain_of(local), list(source)
        )
        for ref, positions in source.items():
            parents, binding = origins[ref]
            for peer in peers:
                use = Use(
                    "verify_identity",
                    Target(kind="submission", ref=ref),
                    binding_revision=binding,
                    positions=tuple(positions),
                    input_positions=tuple(positions),
                    identity_scope=IdentityScope(peer=peer, scope_key=scope),
                )
                permits.append(_permit(tx, local, use, parents))
    occurrences = {x for side in sides for x in side.values()}
    facts = (
        ingestion.source_facts(
            tx, occurrences, at, None, at_point=True, known_at=known_at
        )
        if occurrences
        else {}
    )
    left, right = ({facts[x][0] for x in side.values() if x in facts} for side in sides)
    return Identities(sides, facts, when, link_snapshot(tx, left, right, *when))


@dataclass
class Authorization:
    relation: object
    policy: object
    permits: tuple
    outputs: dict[str, int]
    mapping: object = None
    identities: Identities | None = None
    decision: object = None

    def review(self, tx):
        for proof in self.permits:
            proof.review(tx)
        if self.identities:
            self.identities.review(tx)

    def basis(self):
        mapping = self.policy.combination.mapping
        identity_kind = None
        if self.identities:
            identity_kind = (
                "source_object" if self.identities.source_sides else "entity"
            )
        return {
            "mapping": str(mapping) if mapping else None,
            "operation": self.policy.combination.operation,
            "identityKind": identity_kind,
            "grants": [str(p.decision.grant_id) for p in self.permits],
            "sourceFacts": self.identities.sources() if self.identities else [],
            "identity": self.identities.evidence() if self.identities else None,
        }

    def record(self, tx, ctx):
        rule = self.policy
        term = rule.combination
        target = Target(kind="revision", ref=term.mapping or term.inputs[0].revision)
        self.decision = audit(
            tx,
            ctx,
            Use("combine", target),
            "allowed",
            combination=term.model_dump(mode="json", by_alias=True),
            validAt=rule.valid_at.isoformat(),
            recipient=ctx.identity.response_recipient,
            outputs=tuple(self.outputs),
        )
        tx.execute(
            """INSERT INTO governance.combination_use(decision_id,operation,mapping_revision,endpoints,grants,identity_basis)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (
                self.decision,
                term.operation,
                term.mapping,
                Jsonb(rule.model_dump(mode="json")),
                [p.decision.grant_id for p in self.permits],
                Jsonb(self.identities.evidence()) if self.identities else None,
            ),
        )

    def options(self, read):
        term = self.policy.combination
        options = {"conversions": {c.rule: c.operation for c in term.conversions}}
        if self.identities:

            def scope(left, right):
                return self.identities.scoped(
                    (read[self.relation.left].positions[i] for i in left),
                    (read[self.relation.right].positions[i] for i in right),
                )

            options["identity_scope"] = scope
        return options


def _matches(rule, relation, node, items, paths):
    term = rule.combination
    if term.operation != relation.operation:
        return False
    if node and (
        term.how != node.how
        or term.identity != node.identity
        or term.mapping != node.mapping
    ):
        return False
    for i, (end, item) in enumerate(zip(term.inputs, items, strict=True)):
        if (
            end.domain != item.ctx.domain
            or end.role != item.item.source.role
            or end.ordinal != item.item.source.ordinal
            or end.target != item.item.target
        ):
            return False
        model = item.fixed.model
        if end.revision not in (model.revision, model.contract_revision):
            return False
        if (
            node
            and tuple(actual_path(path, item.item.aliases) for path in relation.keys[i])
            != end.keys
        ):
            return False
        # 客户端声明的列是获准用途上界；隐藏条件始终另随本地处理决定，不要求向对侧披露。
        allowed = set()
        for p in end.projection:
            try:
                allowed.update(leaf_paths(model.descriptor.field(p).value, p))
            except KeyError:
                return False
        if not paths[i] <= allowed | set(end.keys):
            return False
    return term.target_grain == items[1].layout.actual.grain


def admit(tx, ctx, request, definition, opened, outlets, dependencies):
    route = definition.route
    domains = {k: x.ctx.domain for k, x in opened.items()}
    obligations = required(route, domains)
    if not obligations:
        return ()
    # 同一组依赖在多端共用图和单端重读时，拓扑访问次序可以不同。
    positions = {interaction: {} for interaction in obligations}
    for key, outlet in outlets.items():
        local = obligations if outlet is route else required(outlet, domains)
        for ordinal, interaction in enumerate(local):
            positions[interaction][key] = ordinal
    links = []
    for interaction in obligations:
        items = (opened[interaction.left], opened[interaction.right])
        site = interaction.site
        node = route.steps[site].node if site else None
        active = positions[interaction]
        paths = [
            frozenset(path for key in active for path in dependencies[key][slot])
            for slot in (interaction.left, interaction.right)
        ]
        options = [
            r
            for r in request.combinations
            if _matches(r, interaction, node, items, paths)
        ]
        if len(options) != 1:
            _forbid()
        policy = options[0]
        term, at = policy.combination, policy.valid_at
        permits = []
        for i, (end, item) in enumerate(zip(term.inputs, items, strict=True)):
            target = item.item.target
            if (
                isinstance(target, Current)
                and target.valid_at
                and target.valid_at != at
            ):
                raise LogicError("inconsistent_mapping_time", ("validAt",))
            effective = paths[i] | (
                item.prior.decision.dependencies - item.layout.fields
            )
            use = Use(
                "combine",
                Target(kind="revision", ref=end.revision),
                fields=tuple(sorted(effective)),
                recipient=ctx.identity.response_recipient,
                other_target=items[1 - i].prior.use.target,
                combination=term,
                valid_at=at,
            )
            permits.append(
                _permit(tx, item.ctx, use, (term.mapping,) if term.mapping else ())
            )
        if term.mapping and ctx.domain not in {e.domain for e in term.inputs}:
            permits.append(
                _permit(
                    tx,
                    ctx,
                    Use(
                        "compare",
                        Target(kind="revision", ref=term.mapping),
                        combine=True,
                        combination=term,
                        valid_at=at,
                    ),
                )
            )
        mapped = _mapping(tx, ctx, term, at, items, node) if node else None
        identities = None
        if term.identity:
            if (member_source(route, node.left), member_source(route, node.right)) != (
                interaction.left,
                interaction.right,
            ):
                raise LogicError("member_identity_required", (node.key, "identity"))
            history = {
                i.item.target.known_at
                for i in items
                if isinstance(i.item.target, Current)
            }
            if len(history) > 1:
                raise LogicError("inconsistent_identity_time", (node.key,))
            known_at = request.consistency.known_at or next(iter(history), None)
            identities = _identities(
                tx, ctx, items, term.scope_key, at, known_at, permits, mapped
            )
        links.append(
            Authorization(
                interaction, policy, tuple(permits), active, mapped, identities
            )
        )
    return tuple(links)


def mappings(links):
    return {link.relation.site: link.mapping for link in links if link.mapping}


def options(tx, route, read, links):
    out = {
        link.relation.site: link.options(read)
        for link in links
        if link.relation.site in route.steps
    }
    codes = {}
    for ref, step in route.steps.items():
        node = step.node
        if not isinstance(node, Aggregate):
            continue
        source = node.source
        parent = route.steps[source].node if isinstance(source, PortRef) else None
        link = next((l for l in links if l.relation.site == source), None)
        if link and link.policy.combination.allocations:
            out[ref] = {
                "approved_allocations": frozenset(link.policy.combination.allocations)
            }
        bases = {m.basis for m in node.measures} & {"source_object", "entity"}
        if not bases:
            continue
        if "entity" in bases and (
            not link
            or not link.identities
            or link.identities.source_sides
            or parent.how == "anti"
        ):
            raise LogicError("member_identity_required", (node.key, "entity"))
        left = parent.left if isinstance(parent, Join) else source
        slot = member_source(route, left)
        if slot not in codes:
            item = read[slot]
            origins = _occurrences(item.opened)
            selected = [origins[p] for p in item.positions]
            known = getattr(item.opened.item.target, "known_at", None)
            stable = ingestion.member_codes(tx, set(selected), known)
            codes[slot] = tuple(stable.get(p) for p in selected)
        out.setdefault(ref, {})["member_codes"] = (left, codes[slot], bases)
    return out
