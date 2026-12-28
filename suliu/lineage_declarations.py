"""U01 计算修订与虚拟目标的静态依赖。只读已签表达和选择，不打开任何成员。"""

from collections import defaultdict
from functools import cache
from uuid import UUID

from .computation.composition import compose
from .computation.logic import Computation
from .computation.planning import actual_path, plan
from .computation.relation_types import Join
from .computation.request import Binding
from .lineage_records import PRODUCTION_USES, RECORDED_INPUTS
from .model.comparison import Operation, predicate_operation
from .model.targets import Current

_CANDIDATES = """
, references_to_check AS (
    SELECT revision_id FROM computation.dependency
    WHERE model_revision=%(ref)s OR mapping_revision=%(ref)s
    UNION
    SELECT d.revision_id FROM computation.dependency d
        JOIN references_to_check u ON u.revision_id=d.upstream_id
), virtual AS (
    SELECT r.id,r.dataset_id,r.scope_key,r.virtual_calculation,r.virtual_port,r.model_revision,
           r.virtual_binding,chosen.id AS selection,coalesce(a.revision_id=r.id,false) AS current
    FROM storage.revision r
    JOIN storage.dataset ds ON ds.id=r.dataset_id
    JOIN model.domain d ON d.id=ds.domain_id
    JOIN LATERAL (SELECT id FROM storage.adoption WHERE revision_id=r.id
                  ORDER BY number DESC LIMIT 1) chosen ON true
    LEFT JOIN active a ON a.dataset_id=r.dataset_id AND a.scope_key=r.scope_key
    WHERE r.virtual_calculation IS NOT NULL AND d.organization=%(org)s
), addresses AS (
    SELECT v.id,b,
        CASE WHEN b#>>'{target,kind}'='content' THEN (b#>>'{target,ref}')::uuid
             ELSE selected.revision_id END AS content,
        CASE WHEN b#>>'{target,kind}'='result' THEN (b#>>'{target,ref}')::uuid END AS result
    FROM virtual v CROSS JOIN LATERAL jsonb_array_elements(v.virtual_binding->'inputs') b
    LEFT JOIN LATERAL (
        SELECT a.revision_id FROM storage.adoption a
        WHERE b#>>'{target,kind}'='dataset' AND a.dataset_id=(b#>>'{target,ref}')::uuid
          AND (b#>>'{target,scope_key}' IS NULL OR a.scope_key=b#>>'{target,scope_key}')
          AND CASE WHEN b#>>'{target,selections}' IS NOT NULL THEN b#>'{target,selections}' ? a.id::text
            ELSE a.id=(SELECT id FROM storage.adoption s
                 WHERE s.dataset_id=a.dataset_id AND s.scope_key=a.scope_key
                   AND (b#>>'{target,known_at}' IS NULL OR s.effective_at<=(b#>>'{target,known_at}')::timestamptz)
                 ORDER BY number DESC LIMIT 1) END
    ) selected ON true
), potential AS (
    SELECT a.id,b,content,
        ((b->>'revision')::uuid=%(ref)s
         OR (b#>>'{target,kind}'='source_slice' AND (b#>>'{target,ref}')::uuid IN (SELECT id FROM receipts))
         OR content IN (SELECT id FROM contents)) AS direct,
        ARRAY(SELECT DISTINCT h.part FROM products p JOIN inherited h ON p.ref=h.ref
              WHERE p.content_id=a.content OR p.result_id=a.result) AS history
    FROM addresses a
), relevant AS (
    SELECT v.id FROM virtual v WHERE v.model_revision=%(ref)s
       OR v.virtual_calculation IN (SELECT revision_id FROM references_to_check)
       OR EXISTS (SELECT FROM potential p WHERE p.id=v.id AND (p.direct OR cardinality(p.history)>0))
    UNION
    SELECT p.id FROM potential p JOIN relevant r ON r.id=p.content
), rules AS (
    SELECT v.* FROM virtual v JOIN relevant r ON v.id=r.id
), needed AS (
    SELECT revision_id FROM (
        SELECT revision_id FROM references_to_check
        UNION SELECT virtual_calculation FROM rules
    ) heads
    UNION
    SELECT d.upstream_id FROM computation.dependency d JOIN needed p ON p.revision_id=d.revision_id
    WHERE d.upstream_id IS NOT NULL
)
SELECT c.ref,c.body,c.stopped_by IS NULL,d.domain_key,
       c.ref IN (SELECT revision_id FROM references_to_check),
       ARRAY(SELECT jsonb_build_object('content',r.id,'dataset',r.dataset_id,'scope',r.scope_key,
              'current',r.current,'selection',r.selection,'own',r.model_revision=%(ref)s,
              'output',r.virtual_port,'bindings',
              ARRAY(SELECT jsonb_build_object('input',p.b,'content',p.content,
                           'direct',p.direct,'history',p.history)
                    FROM potential p WHERE p.id=r.id
                      AND (p.direct OR cardinality(p.history)>0 OR p.content IN (SELECT id FROM relevant))))
             FROM rules r WHERE r.virtual_calculation=c.ref)
FROM needed n JOIN computation.revision c ON c.ref=n.revision_id
JOIN computation.definition cd ON cd.ref=c.definition_id JOIN model.domain d ON d.id=cd.domain_id
WHERE d.organization=%(org)s
"""


def _operations(route, slot, aliases=()):
    for term in route.inputs[slot]:
        if term.path is None:
            continue
        path = actual_path(term.path, aliases)
        if term.use == "match":
            yield Operation(action="equality", path=path)
        elif term.predicate:
            yield predicate_operation(path, term.predicate.op)
        else:
            yield Operation(path=path)
    requirement = route.requirements.get(slot)
    if requirement:
        if requirement.ordered:
            yield Operation(action="order")
        for path in requirement.key:
            yield Operation(action="equality", path=actual_path(path, aliases))


def _row(kind, ref, via, operations, outputs, *, domain, current, fixed, **facts):
    return {
        "kind": kind,
        "id": str(ref),
        "domain": domain,
        "blocking": current and fixed,
        "facts": {
            "current": current,
            "via": sorted(str(r) for r in via),
            "operations": [
                op.model_dump(mode="json") for op in dict.fromkeys(operations)
            ],
            "outputs": sorted(outputs),
            **facts,
        },
    }


def declarations(tx, organization, revision, origins_sql):
    rows = tx.execute(
        origins_sql + RECORDED_INPUTS + PRODUCTION_USES + _CANDIDATES,
        {"ref": revision, "org": organization, "include_results": False},
    ).fetchall()
    bodies = {ref: Computation.model_validate(body) for ref, body, *_ in rows}

    @cache
    def resolve(ref, key):
        definition = bodies[ref]
        route = plan(definition, (key,))
        nested = []
        via = set()
        operations = []
        for slot, requirement in route.requirements.items():
            if requirement.revision == revision:
                operations.extend(_operations(route, slot))
                via.add(revision)
        if any(
            isinstance(s.node, Join) and s.node.mapping == revision
            for s in route.steps.values()
        ):
            via.add(revision)
        direct = bool(via)
        for edge in definition.includes:
            if edge.slot not in route.inputs:
                continue
            child, uses, paths, _ = resolve(edge.revision, edge.output)
            nested.append((edge, child))
            if uses:
                via.add(edge.revision)
                operations.extend(paths)
        if nested:
            route = plan(compose(definition, route, nested), (key,))
        return route, via, operations, direct

    results = []
    rules, seeds = {}, set()
    parents, closure = defaultdict(list), defaultdict(set)
    for ref, _, current, domain, candidate, virtual in rows:
        if not (candidate or virtual):
            continue
        if candidate:
            outputs, uses, operations, fixed = [], set(), [], False
            for port in bodies[ref].outputs:
                _, via, required, direct = resolve(ref, port.key)
                if via:
                    outputs.append(port.key)
                    uses.update(via)
                    operations.extend(required)
                    fixed |= direct
            if outputs:
                results.append(
                    _row(
                        "calculation",
                        ref,
                        uses,
                        operations,
                        outputs,
                        domain=domain,
                        current=current,
                        fixed=fixed,
                    )
                )
        for rule in virtual:
            key = rule.pop("output")
            route, matching, required, _ = resolve(ref, key)
            own = rule.pop("own")
            uses, operations = {ref}, list(required)
            fixed, dynamic, history = bool(matching or own), False, []
            if own:
                operations.append(Operation())
            root = rule["content"]
            for item in rule.pop("bindings"):
                material = Binding.model_validate(item["input"])
                if material.source not in route.inputs:
                    continue
                address = material.target
                changing = isinstance(address, Current) and not (
                    address.selections or address.known_at
                )
                if item["direct"] or item["history"]:
                    dynamic |= changing
                    uses.add(address.ref)
                if item["direct"]:
                    fixed |= not changing or material.revision == revision
                    operations.extend(
                        _operations(route, material.source, material.aliases)
                    )
                if item["history"]:
                    history.extend(item["history"])
                if item["content"]:
                    parents[item["content"]].append((root, address.ref, changing))
            rules[root] = _row(
                "virtual",
                UUID(rule["selection"]),
                uses,
                operations,
                [key],
                domain=domain,
                fixed=fixed,
                dynamic=dynamic,
                parts=history,
                **rule,
            )
            if fixed or dynamic or history:
                seeds.add(root)

    # 只沿所选输出真正引用的角色向上扩展。已有生产保留原字段解释，
    # 不把下游端重命名的字段套回原模型，也不把历史引用升级为直接退役阻断。
    for seed in sorted(seeds):
        facts = rules[seed]["facts"]
        queue = [(seed, facts["dynamic"])]
        visited = set()
        while queue:
            child, changing = queue.pop()
            if (child, changing) in visited:
                continue
            visited.add((child, changing))
            for parent, target, dynamic in parents[child]:
                rule = rules[parent]["facts"]
                rule["dynamic"] |= changing or dynamic
                rule["via"] = sorted({*rule["via"], str(target)})
                closure[parent].add(seed)
                queue.append((parent, changing or dynamic))
    for root, rule in rules.items():
        if root not in seeds and root not in closure:
            continue
        facts = rule["facts"]
        for seed in sorted(closure[root] - {root}):
            for key in ("operations", "parts"):
                for item in rules[seed]["facts"][key]:
                    if item not in facts[key]:
                        facts[key].append(item)
        results.append(rule)
    return results
