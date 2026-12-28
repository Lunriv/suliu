"""从实际生产关系定位关联输出。沿原交接与生产引用追踪，不运行登记规则。"""

from dataclasses import replace

from psycopg.rows import dict_row

from . import lineage_members
from .governance.policy import Target, Use
from .governance.records import GrantError, require
from .lineage_records import RECORDED_INPUTS

TARGETS = ("result", "computation", "calculation")
DECISIONS = ("combination_grant", "identity_decision")
PRODUCERS = (
    "source",
    "submission",
    "dataset",
    "content",
    "mapping",
    *TARGETS,
    *DECISIONS,
)


def check_decision(tx, ctx, target):
    """历史只查决定引用和使用范围，不返回身份结论、两侧内部键或查证依据。"""
    if target.kind == "combination_grant":
        exists = tx.execute(
            """SELECT FROM governance.grant_record
            WHERE id=%s AND organization=%s AND domain_key=%s
              AND permissions->'actions' ? 'combine'""",
            (target.ref, ctx.identity.organization, ctx.domain),
        ).fetchone()
        if exists is None:
            raise GrantError("not_found")
        return
    rows = tx.execute(
        """SELECT a.domain_key,b.domain_key FROM governance.identity_link i
           JOIN governance.audit a ON a.id=i.first_audit JOIN governance.audit b ON b.id=i.second_audit
           WHERE i.id=%s AND a.identity_context->>'organization'=%s
             AND b.identity_context->>'organization'=%s""",
        (target.ref, ctx.identity.organization, ctx.identity.organization),
    ).fetchone()
    if not rows or ctx.domain not in rows:
        raise GrantError("not_found")
    for domain in sorted(set(rows) - {ctx.domain}):
        require(tx, replace(ctx, domain=domain), Use("trace", Target(kind="domain")))


def parameters(ctx, selection, *, grant=None, identity=None):
    target, scope = selection.target, selection.scope
    return {
        "org": ctx.identity.organization,
        "include_results": False,
        "domain": ctx.domain,
        "target_kind": target.kind,
        "anchor": target.ref,
        "binding": target.binding,
        "path": list(scope.path) if scope.path else None,
        "subject": scope.subject,
        "purpose": scope.purpose,
        "position": scope.position,
        "grant": target.ref if target.kind == "combination_grant" else grant,
        "identity": target.ref if target.kind == "identity_decision" else identity,
    }


# 生产与消费之间只用明确的结果或内容编号连接。UNION 按生产编号去重，
# 同一上游经多条路径抵达同一产物时不会把影响次数当成交付次数。
_GRAPH = (
    """
WITH RECURSIVE calculations AS (
    SELECT c.ref FROM computation.revision c
    JOIN computation.definition f ON f.ref=c.definition_id
    JOIN model.domain d ON d.id=f.domain_id
    WHERE d.organization=%(org)s AND d.domain_key=%(domain)s AND (
       (%(target_kind)s='calculation' AND c.ref=%(anchor)s)
       OR (%(target_kind)s='computation' AND c.definition_id=%(anchor)s))
)"""
    + RECORDED_INPUTS
    + """
, origins AS NOT MATERIALIZED (
    SELECT i.node,s.id AS submission,s.source_id,s.binding_revision,
        b.contract_revision,part->'positions' AS positions,part->'logical' AS logical,
        part->'slicePositions' AS slice_positions,part->'membership' AS membership,
        (part->>'index')::int AS part_index,
        CASE WHEN i.submission_id IS NOT NULL THEN i.grant_id
             WHEN part ? 'membership' THEN (i.membership->>s.id::text)::uuid
             ELSE (i.sources->((part->>'index')::int)->>'grant')::uuid END AS grant_id,
        ARRAY(SELECT leaf FROM jsonb_array_elements(part->'dependencies') leaf
              WHERE EXISTS (SELECT FROM jsonb_array_elements(i.dependencies) dep WHERE dep=leaf)) AS dependencies
    FROM consumed i
    CROSS JOIN LATERAL (
        SELECT jsonb_build_object('positions',i.input_scope->'positions','dependencies',i.dependencies) AS part
        WHERE i.submission_id IS NOT NULL
        UNION ALL
        SELECT value FROM jsonb_array_elements(i.input_scope->'paths')
        UNION ALL
        SELECT jsonb_build_object('membership',mb.membership,'submission',mb.submission_id,
            'positions',mb.positions,'dependencies','[]'::jsonb)
        FROM storage.membership_basis(coalesce((i.input_scope#>>'{timeBasis,content}')::uuid,i.content_id),
            (i.input_scope#>>'{timeBasis,validAt}')::timestamptz) mb
        WHERE i.content_id IS NOT NULL AND NOT EXISTS (
            SELECT FROM consumed earlier WHERE earlier.ref=i.ref AND earlier.is_delivery=i.is_delivery
            AND (cardinality(i.trail)=0 AND cardinality(earlier.trail)=0 OR
                 (i.root_role,i.root_ordinal,i.trail[:cardinality(i.trail)-1])=
                 (earlier.root_role,earlier.root_ordinal,earlier.trail[:cardinality(earlier.trail)-1]))
            AND earlier.role_key=i.role_key AND earlier.ordinal<i.ordinal
            AND earlier.input_scope#>>'{timeBasis,selection}'=i.input_scope#>>'{timeBasis,selection}')
    ) paths
    LEFT JOIN storage.source_part sp ON sp.revision_id=i.content_id
        AND sp.role_key=i.sources->((part->>'index')::int)->>'role'
        AND sp.ordinal=(i.sources->((part->>'index')::int)->>'ordinal')::int
    JOIN ingestion.submission s ON s.id=coalesce(i.submission_id,sp.submission_id,(part->>'submission')::uuid)
    JOIN ingestion.binding b ON (b.source_id,b.revision)=(s.source_id,s.binding_revision)
    WHERE NOT (coalesce(sp.member_count=0,false) AND coalesce(s.change->>'action','') IN ('remove','replace'))
)
"""
)

# 仅取公开的判断依据。保留原执行关系，不在响应中回送绑定参数、行内容和筛选值。
_INPUT = """
jsonb_strip_nulls(jsonb_build_object(
    'role',i.role_key,'ordinal',i.ordinal,'domain',i.domain,'readDecision',i.read_decision,
    'grant',i.grant_id,'producer',i.producer,'dependencyPaths',
    ARRAY(SELECT leaf FROM jsonb_array_elements(i.dependencies) leaf
          WHERE i.inherited OR %(path)s::text[] IS NULL OR
          (ARRAY(SELECT jsonb_array_elements_text(leaf)))[:cardinality(%(path)s::text[])]=%(path)s::text[]),
    'submission',i.submission_id,'dataset',i.dataset_id,'content',i.content_id,
    'result',i.result_id,'selection',i.input_scope->'selection',
    'inherited',CASE WHEN i.inherited AND cardinality(i.trail)=0 THEN true END,
    'readPositions',i.input_scope->'readPositions','segment',i.input_scope->'segment',
    '_readOrdinals',i.input_scope->'readOrdinals',
    'inputOrdinal',i.input_scope->'ordinal',
    'evaluation',CASE WHEN %(expand)s AND i.input_scope ? 'evaluation' THEN jsonb_build_object(
        'output',i.input_scope->'evaluation'->'output','revisions',i.input_scope->'evaluation'->'revisions',
        'count',i.input_scope->'evaluation'->'count','coverage',i.input_scope->'evaluation'->'coverage',
        '_proof',(i.input_scope->'evaluation')-'inputs'-'binding',
        'inputs','[]'::jsonb,'_combinations',i.input_scope->'evaluation'->'combinations') END,
    'origins',(
       SELECT jsonb_agg(jsonb_build_object(
          'source',o.source_id,'binding',o.binding_revision,'contractRevision',o.contract_revision,
          'submission',o.submission,'grant',o.grant_id,'membership',o.membership,
          'positions',o.positions,'logical',o.logical,'offset',i.input_scope->'offset',
          'slicePositions',o.slice_positions,
          'dependencyPaths',ARRAY(SELECT leaf FROM unnest(o.dependencies) leaf
              WHERE %(path)s::text[] IS NULL OR
              (ARRAY(SELECT jsonb_array_elements_text(leaf)))[:cardinality(%(path)s::text[])]=%(path)s::text[])
       ) ORDER BY o.part_index,o.submission)
       FROM {origins} o
       WHERE o.node=i.node
         AND (%(target_kind)s<>'content' OR %(position)s::bigint IS NULL OR
              o.logical @> jsonb_build_array(%(position)s::bigint))
         AND (%(path)s::text[] IS NULL OR EXISTS (
             SELECT FROM unnest(o.dependencies) leaf
             WHERE (ARRAY(SELECT jsonb_array_elements_text(leaf)))[:cardinality(%(path)s::text[])]=%(path)s::text[]))
    )
))
"""

_GRAPH += """
, nested AS (
    SELECT i.is_delivery,i.ref,i.root_role,i.root_ordinal,
        jsonb_agg(jsonb_build_object('trail',i.trail,'input',{material}) ORDER BY i.trail) AS details
    FROM (SELECT *,true AS inherited FROM consumed WHERE %(expand)s AND cardinality(trail)>0
          AND (is_delivery AND %(target_kind)s='delivery' AND ref=%(anchor)s
            OR NOT is_delivery AND %(target_kind)s<>'delivery')) i
    GROUP BY i.is_delivery,i.ref,i.root_role,i.root_ordinal
)
""".format(material=_INPUT.format(origins="origins"))

# 受管位置与路径应来自同一段，避免把一段的隐藏条件附在另一段的位置上。
# 结果输入没有组成段，使用这次读取的本地位置和实际字段。
_INPUT_RANGE = """
(%(position)s::bigint IS NULL AND %(path)s::text[] IS NULL OR EXISTS (
    SELECT FROM jsonb_array_elements(coalesce(nullif(i.input_scope->'paths','[]'),
      jsonb_build_array(jsonb_build_object('logical',i.input_scope->'positions','dependencies',i.dependencies)))) part
    WHERE (%(position)s::bigint IS NULL OR part->'logical' @> jsonb_build_array(%(position)s::bigint))
      AND (%(path)s::text[] IS NULL OR EXISTS (
          SELECT FROM jsonb_array_elements(part->'dependencies') leaf
          WHERE i.dependencies @> jsonb_build_array(leaf)
            AND (ARRAY(SELECT jsonb_array_elements_text(leaf)))[:cardinality(%(path)s::text[])]=%(path)s::text[]))
))
"""

# 根输入匹配原送达位置或受管内容的局部位置。隐藏条件可能改变成员资格，
# 因此按有权读取范围判断影响，不把本次出现在正文中的位置当成唯一依据。
_FORWARD = (
    """
, matched_combinations AS (
    SELECT u.decision_id FROM governance.combination_use u
    JOIN governance.audit a ON a.id=u.decision_id
    WHERE (%(target_kind)s IN ('combination_grant','identity_decision')
        OR %(target_kind)s='mapping' AND u.mapping_revision=%(anchor)s AND a.domain_key=%(domain)s)
      AND a.identity_context->>'organization'=%(org)s
      AND (%(purpose)s::text IS NULL OR a.purpose=%(purpose)s)
      AND (%(subject)s::text IS NULL OR a.identity_context->>'subject'=%(subject)s)
      AND (%(grant)s::uuid IS NULL OR %(grant)s=ANY(u.grants[:2]))
      AND (%(identity)s::uuid IS NULL OR EXISTS (
          SELECT FROM jsonb_array_elements(u.identity_basis) link
          WHERE link#>>'{2,0}'=%(identity)s::uuid::text))
), matched_origins AS (
    SELECT o.* FROM origins o
    WHERE (%(target_kind)s='submission' AND o.submission=%(anchor)s
           OR %(target_kind)s='source' AND o.source_id=%(anchor)s
           AND (%(binding)s::bigint IS NULL OR o.binding_revision=%(binding)s))
      AND (%(position)s::bigint IS NULL OR o.positions @> jsonb_build_array(%(position)s::bigint))
      AND (%(path)s::text[] IS NULL OR EXISTS (
          SELECT FROM unnest(o.dependencies) leaf
          WHERE (ARRAY(SELECT jsonb_array_elements_text(leaf)))[:cardinality(%(path)s::text[])]=%(path)s::text[]))
), matched_inputs AS (
    SELECT i.is_delivery,i.ref,i.root_role AS role_key,i.root_ordinal AS ordinal,
           cardinality(i.trail)>0 AS inherited
    FROM consumed i
    WHERE i.domain=%(domain)s AND (%(purpose)s::text IS NULL OR i.purpose=%(purpose)s)
      AND (%(subject)s::text IS NULL OR i.subject=%(subject)s
        OR (%(target_kind)s IN ('source','submission') AND i.processor=%(subject)s))
      AND (
        ((%(target_kind)s='result' AND i.result_id=%(anchor)s
            OR %(target_kind)s='content' AND i.content_id=%(anchor)s
            OR %(target_kind)s='dataset' AND i.dataset_id=%(anchor)s)
            AND """
    + _INPUT_RANGE
    + """)
        OR (%(target_kind)s IN ('source','submission') AND EXISTS (
            SELECT FROM matched_origins part WHERE part.node=i.node
        ))
      )
    UNION ALL
    -- 虚拟版登记动作本身不是一次求值。只匹配此次真正执行的规则和绑定。
    SELECT i.is_delivery,i.ref,i.root_role,i.root_ordinal,true
    FROM consumed i
    JOIN LATERAL (SELECT s.decision_id FROM storage.adoption s WHERE s.revision_id=i.content_id
                  ORDER BY s.number LIMIT 1) registered ON true
    JOIN governance.audit a ON a.id=registered.decision_id
    WHERE i.input_scope ? 'evaluation' AND a.domain_key=%(domain)s
      AND (%(purpose)s::text IS NULL OR a.purpose=%(purpose)s)
      AND (%(subject)s::text IS NULL OR a.identity_context->>'subject'=%(subject)s)
      AND EXISTS (SELECT FROM calculations c WHERE i.input_scope#>'{evaluation,revisions}' ? c.ref::text)
    UNION ALL
    -- 虚拟重读按此次实际核过的组合和身份决定定位。登记版本不能证明发生过组合。
    SELECT i.is_delivery,i.ref,i.root_role,i.root_ordinal,true FROM consumed i
    WHERE %(target_kind)s IN ('mapping','combination_grant','identity_decision') AND i.input_scope ? 'evaluation'
      AND (%(purpose)s::text IS NULL OR i.purpose=%(purpose)s)
      AND (%(subject)s::text IS NULL OR i.subject=%(subject)s)
      AND EXISTS (
        SELECT FROM jsonb_array_elements(i.input_scope#>'{evaluation,combinations}') term
        WHERE (%(target_kind)s<>'mapping' OR term->>'mapping'=%(anchor)s::uuid::text)
          AND (%(grant)s::uuid IS NULL OR %(grant)s::uuid::text IN (
              term#>>'{grants,0}',term#>>'{grants,1}'))
          AND (%(identity)s::uuid IS NULL OR EXISTS (
              SELECT FROM jsonb_array_elements(nullif(term->'identity','null'::jsonb)) link
              WHERE link#>>'{2,0}'=%(identity)s::uuid::text)))
), roots AS (
    SELECT ref,role_key,ordinal FROM matched_inputs WHERE NOT is_delivery
    UNION ALL
    SELECT p.production_id,NULL,NULL FROM matched_combinations m
    JOIN computation.production_combination p USING (decision_id)
    UNION ALL
    SELECT p.ref,NULL,NULL FROM products p
    WHERE p.adopted_result IS NULL AND p.domain=%(domain)s AND (%(purpose)s::text IS NULL OR p.purpose=%(purpose)s)
      AND (%(subject)s::text IS NULL OR p.subject=%(subject)s)
      AND EXISTS (SELECT FROM calculations c WHERE c.ref=p.calculation_id OR p.revisions ? c.ref::text)
), affected(ref) AS (
    SELECT ref FROM roots
    UNION
    SELECT i.ref FROM affected p JOIN consumed i ON i.producer=p.ref WHERE NOT i.is_delivery
), affected_inputs AS (
    SELECT is_delivery,ref,role_key,ordinal,inherited FROM matched_inputs
    UNION ALL
    SELECT i.is_delivery,i.ref,i.root_role,i.root_ordinal,true
    FROM consumed i JOIN affected p ON i.producer=p.ref
)
"""
)

_BACKWARD = """
, affected(ref) AS (
    SELECT p.ref FROM products p WHERE p.domain=%(domain)s
      AND (%(target_kind)s='result' AND p.result_id=%(anchor)s
          OR %(target_kind)s='content' AND p.content_id=%(anchor)s)
    UNION
    SELECT i.producer FROM affected p JOIN consumed i ON i.ref=p.ref
    WHERE NOT i.is_delivery AND i.producer IS NOT NULL
)
"""

# 端口证据来自实际展开的引用版。静态依赖表里的未选端不参加影响清查。
DELIVERY_GRAPH = (
    _GRAPH
    + _FORWARD
    + """
, calculation_outputs AS (
    SELECT h.id,o.output_key FROM service.handoff h
    JOIN governance.audit a ON a.id=h.disclosure_id
    JOIN service.output_scope o ON o.delivery_id=h.id
    WHERE a.identity_context->>'organization'=%(org)s AND a.domain_key=%(domain)s
      AND (%(purpose)s::text IS NULL OR h.purpose=%(purpose)s)
      AND (%(subject)s::text IS NULL OR a.identity_context->>'subject'=%(subject)s)
      AND EXISTS (SELECT FROM calculations c WHERE c.ref=h.calculation_id
         OR h.query_basis->'evidence'->o.output_key->'revisions' ? c.ref::text)
    UNION
    SELECT c.delivery_id,c.output_key FROM service.output_combination c
    JOIN matched_combinations m USING (decision_id)
), calculation_inputs AS (
    SELECT DISTINCT c.id,i.role_key,i.ordinal FROM calculation_outputs c JOIN service.output_input i
        ON i.delivery_id=c.id AND i.output_key=c.output_key
), inspected_delivery AS (
    -- 在签发域或实际输入域定位整次交接。列出全部实用域后逐域核权，不回送局部交接。
    SELECT h.id FROM service.handoff h JOIN governance.audit owner ON owner.id=h.disclosure_id
    WHERE %(target_kind)s='delivery' AND h.id=%(anchor)s
      AND owner.identity_context->>'organization'=%(org)s AND (
        owner.domain_key=%(domain)s OR EXISTS (
          SELECT FROM service.delivery_input i JOIN governance.audit a ON a.id=i.read_decision
          WHERE i.delivery_id=h.id AND a.domain_key=%(domain)s
            AND a.identity_context->>'organization'=%(org)s))
), virtual_hits AS (
    SELECT ref,role_key,ordinal,bool_or(inherited) AS inherited
    FROM affected_inputs WHERE is_delivery GROUP BY ref,role_key,ordinal
), derived AS (
    SELECT h.id,h.recipient,i.role_key,i.ordinal,p.ref AS producer,
        owner.domain_key AS delivery_domain,a.domain_key AS input_domain,
        (f.ref IS NOT NULL OR coalesce(v.inherited,false)) AS inherited
    FROM service.handoff h JOIN service.delivery_input i ON i.delivery_id=h.id
    JOIN governance.audit owner ON owner.id=h.disclosure_id
    JOIN governance.audit a ON a.id=i.read_decision
    LEFT JOIN service.selection chosen ON chosen.id=h.selection_id
    LEFT JOIN storage.revision r ON r.id=i.content_id
    LEFT JOIN products p ON p.result_id=i.result_id OR p.content_id=i.content_id
    LEFT JOIN affected f ON f.ref=p.ref
    LEFT JOIN virtual_hits v ON (v.ref,v.role_key,v.ordinal)=(i.delivery_id,i.role_key,i.ordinal)
    WHERE owner.identity_context->>'organization'=%(org)s AND a.identity_context->>'organization'=%(org)s
      AND (f.ref IS NOT NULL OR v.ref IS NOT NULL
        OR ((i.result_id IS NOT NULL OR p.ref IS NOT NULL OR i.input_scope ? 'evaluation') AND (
            EXISTS (SELECT FROM inspected_delivery d WHERE d.id=h.id)
            OR (owner.domain_key=%(domain)s
              AND (%(subject)s::text IS NULL OR owner.identity_context->>'subject'=%(subject)s)
              AND (%(purpose)s::text IS NULL OR h.purpose=%(purpose)s)
              AND (%(target_kind)s='release' AND chosen.release_id=%(anchor)s
                OR %(target_kind)s='supply_selection' AND h.selection_id=%(anchor)s
                OR %(target_kind)s='mapping' AND i.mapping_revision=%(anchor)s
                   AND %(identity)s::uuid IS NULL AND (%(grant)s::uuid IS NULL OR i.mapping_grant=%(grant)s)))
            OR EXISTS (SELECT FROM calculation_inputs c WHERE (c.id,c.role_key,c.ordinal)=(h.id,i.role_key,i.ordinal))
            OR (a.domain_key=%(domain)s AND (
                %(target_kind)s='result' AND i.result_id=%(anchor)s
                OR %(target_kind)s='dataset' AND r.dataset_id=%(anchor)s
                OR %(target_kind)s='content' AND i.content_id=%(anchor)s)
              AND (%(subject)s::text IS NULL OR a.identity_context->>'subject'=%(subject)s)
              AND (%(purpose)s::text IS NULL OR h.purpose=%(purpose)s)
              AND """
    + _INPUT_RANGE
    + """)
        )))
)
"""
)

_PRODUCTIONS = """
, selected AS (
    SELECT p.* FROM products p JOIN affected f ON f.ref=p.ref
), report_inputs AS (
    SELECT i.*,{inherited} AS inherited
    FROM consumed i JOIN affected f ON f.ref=i.ref
    WHERE NOT i.is_delivery AND cardinality(i.trail)=0
    {scope}
), summary AS (
    SELECT count(*) AS matched,ARRAY(
      SELECT domain FROM selected
      UNION SELECT c.domain FROM consumed c JOIN selected p ON c.ref=p.ref WHERE NOT c.is_delivery
    ) AS domains FROM selected
)
SELECT p.ref,p.domain,p.subject,p.purpose,p.decision_id,p.output_key,p.calculation_id,p.happened_at,
    p.result_id,p.content_id,p.revisions,p.adopted_result,p.selection,t.matched,t.domains,
    (SELECT src.evidence FROM computation.production src WHERE src.ref=p.ref) AS proof,
    statement_timestamp() AS cutoff,
    ARRAY(SELECT decision_id FROM computation.production_combination z WHERE z.production_id=p.ref
          ORDER BY decision_id) AS combinations,
    coalesce((
        SELECT jsonb_agg({material} || jsonb_strip_nulls(jsonb_build_object('_children',n.details))
                        ORDER BY i.role_key,i.ordinal)
        FROM report_inputs i
        LEFT JOIN nested n ON NOT n.is_delivery AND (n.ref,n.root_role,n.root_ordinal)=(i.ref,i.role_key,i.ordinal)
        WHERE i.ref=p.ref
    ),'[]') AS inputs
FROM selected p CROSS JOIN summary t
WHERE %(after)s::uuid IS NULL OR p.ref>%(after)s
ORDER BY p.ref LIMIT %(limit)s
"""

_FORWARD_SCOPE = """
    AND (EXISTS (SELECT FROM roots r WHERE r.ref=i.ref AND r.role_key IS NULL)
      OR EXISTS (SELECT FROM affected_inputs u WHERE NOT u.is_delivery
          AND (u.ref,u.role_key,u.ordinal)=(i.ref,i.role_key,i.ordinal)))
"""

_INHERITED = """
    EXISTS (SELECT FROM affected_inputs u WHERE NOT u.is_delivery AND u.inherited
        AND (u.ref,u.role_key,u.ordinal)=(i.ref,i.role_key,i.ordinal))
"""


# 只有逐级证明单输入、逐行传递时，才把上游位置换算成产物内的位置。
# 普通生产由生产编号定位，虚拟求值由原交接内的输入段和嵌套路径定位。
# 限定分卷追溯的范围，不改变 affected 的可达性或后续使用阻断。
FILE_COORDINATES = """
, file_steps AS (
    SELECT coalesce(to_jsonb(i.producer),i.node) AS source,
        coalesce(parent.node,to_jsonb(i.ref)) AS destination,
        coalesce(parent.input_scope->'evaluation',p.evidence) AS proof,
        count(*) OVER (PARTITION BY coalesce(parent.node,to_jsonb(i.ref))) AS inputs,
        i.input_scope AS scope,i.submission_id,i.result_id,i.content_id,i.node
    FROM consumed i
    LEFT JOIN consumed parent ON cardinality(i.trail)>0 AND parent.node=jsonb_build_array(
        i.is_delivery,i.ref,i.root_role,i.root_ordinal,i.trail[:cardinality(i.trail)-1])
    LEFT JOIN computation.production p ON NOT i.is_delivery AND cardinality(i.trail)=0 AND p.ref=i.ref
    WHERE %(position)s::bigint IS NOT NULL
      AND EXISTS (SELECT FROM derived d JOIN service.handoff h ON h.id=d.id
                  WHERE d.inherited AND h.file_manifest IS NOT NULL)
      AND (NOT i.is_delivery AND EXISTS (SELECT FROM affected a WHERE a.ref=i.ref)
           OR i.is_delivery AND cardinality(i.trail)>0 AND EXISTS (
               SELECT FROM derived d WHERE (d.id,d.role_key,d.ordinal)=(i.ref,i.root_role,i.root_ordinal)))
), row_links AS (
    SELECT source,destination,submission_id,content_id,result_id,node,
        (NOT proof ? 'aliases' AND NOT EXISTS (
            SELECT FROM jsonb_array_elements(proof->'steps') s,jsonb_array_elements(s->'operands') op
            WHERE op->>'use'<>'members' AND
                (op->>'use'<>'project' OR op->'path'<>jsonb_build_array(op->'output'))
        )) AS same_paths,
        ARRAY(SELECT jsonb_array_elements_text(scope->'readPositions')::bigint) AS coordinates
    FROM file_steps
    WHERE inputs=1 AND scope ? 'readPositions' AND NOT scope ? 'timeBasis'
      AND (proof->>'adoptedResult'=result_id::text OR
           (proof->'requires'='[]' AND jsonb_array_length(proof->'steps')>0 AND NOT EXISTS (
              SELECT FROM jsonb_array_elements(proof->'steps') s,
                  LATERAL (SELECT s->'metrics' AS m) metrics
              WHERE jsonb_array_length(s->'parents')<>1 OR NOT m ? 'origins'
                OR m ?| ARRAY['distinctBy','unnest'] OR m->'excluded' IS DISTINCT FROM '[]'::jsonb
                OR m->'parents' IS DISTINCT FROM m->'members' OR m->'truncated'='true'
                OR EXISTS (SELECT FROM jsonb_array_elements(m->'origins') WITH ORDINALITY rows(items,n)
                    WHERE jsonb_array_length(items)<>1 OR (items#>>'{0,row}')::bigint IS DISTINCT FROM n-1
                      OR items#>'{0,controls}' IS DISTINCT FROM '[]'::jsonb)
           )))
), translated(destination,position,same_paths) AS (
    SELECT r.destination,array_position(r.coordinates,local.pos)-1,r.same_paths FROM row_links r
    CROSS JOIN LATERAL (
        SELECT %(position)s::bigint AS pos
        WHERE r.submission_id=%(submission)s OR r.content_id=%(content)s
           OR %(target_kind)s='result' AND r.result_id=%(anchor)s
        UNION ALL
        -- 受管组成按原提交定位时，同号的逻辑位置与来源位置不能混用。
        SELECT (o.logical->>(n-1)::int)::bigint
        FROM matched_origins o,jsonb_array_elements_text(o.positions) WITH ORDINALITY v(pos,n)
        WHERE o.node=r.node AND o.logical IS NOT NULL AND o.membership IS NULL
          AND pos::bigint=%(position)s::bigint
    ) local
    UNION
    SELECT r.destination,array_position(r.coordinates,t.position::bigint)-1,r.same_paths AND t.same_paths
    FROM translated t JOIN row_links r ON r.source=t.destination WHERE t.position IS NOT NULL
)
"""


def _combination_use(operation, mapping, grants, identity_kind, identity):
    return {
        "operation": operation,
        "mapping": mapping,
        "grants": grants[:2],
        "identityKind": identity_kind,
        "identityDecisions": list(
            dict.fromkeys(link[2][0] for link in identity or () if link[2])
        ),
    }


def attach_combinations(tx, ctx, records, checked):
    """只附公开引用。额外的查证许可、判断结果、身份材料和内部匹配键不转交。"""
    refs = {str(ref) for row in records for ref in row["combinations"]}
    if not refs:
        return
    uses = {}
    domains = set()
    for (
        ref,
        domain,
        operation,
        mapping,
        grants,
        identity,
        kind,
        first,
        second,
    ) in tx.execute(
        """SELECT u.decision_id,a.domain_key,u.operation,u.mapping_revision,u.grants[:2],u.identity_basis,
            CASE WHEN u.identity_basis IS NULL THEN NULL
                 WHEN 'entity' IN (m.body#>>'{source,identity}',m.body#>>'{target,identity}') THEN 'entity'
                 ELSE 'source_object' END,
            u.endpoints#>>'{combination,inputs,0,domain}',u.endpoints#>>'{combination,inputs,1,domain}'
        FROM governance.combination_use u JOIN governance.audit a ON a.id=u.decision_id
        LEFT JOIN model.revision m ON m.id=u.mapping_revision
        WHERE u.decision_id=ANY(%s::uuid[]) AND a.identity_context->>'organization'=%s""",
        (sorted(refs), ctx.identity.organization),
    ):
        domains.update((domain, first, second))
        uses[str(ref)] = _combination_use(
            operation, mapping, grants, kind, identity
        ) | {"decision": ref}
    if uses.keys() != refs:
        raise GrantError("not_found")
    for domain in sorted(domains - set(checked) - {ctx.domain}):
        require(tx, replace(ctx, domain=domain), Use("trace", Target(kind="domain")))
    for row in records:
        if row["combinations"]:
            row["combinationUses"] = [uses[str(ref)] for ref in row["combinations"]]


def _evaluation(item):
    scope = item["evaluation"]
    if links := scope.pop("_combinations", None):
        scope["combinationUses"] = [
            _combination_use(
                t["operation"],
                t.get("mapping"),
                t["grants"],
                t.get("identityKind"),
                t.get("identity"),
            )
            for t in links
        ]
    return scope


def attach_evaluations(inputs):
    """将按实读顺序排列的公示字段还原为树。禁止把内部求值参数转交响应。"""
    for item in inputs or ():
        if "evaluation" not in item:
            continue
        children = item.pop("_children", None)
        parents = {(): _evaluation(item)}
        for child in children or ():
            path = tuple(child["trail"])
            nested = child["input"]
            parents[path[:-1]]["inputs"].append(nested)
            if "evaluation" in nested:
                parents[path] = _evaluation(nested)
        for scope in parents.values():
            lineage_members.attach_members(
                scope["inputs"], scope.pop("_proof", None), scope["count"]
            )
            lineage_members.finalize(scope["inputs"])
    return inputs


def productions(
    tx, ctx, selection, direction, limit, after, *, grant=None, identity=None
):
    backward = direction == "backward"
    statement = _GRAPH + (_BACKWARD if backward else _FORWARD)
    from_source = selection.target.kind in ("source", "submission")
    statement += _PRODUCTIONS.format(
        scope="" if backward else _FORWARD_SCOPE,
        inherited="false" if backward else _INHERITED,
        material=_INPUT.format(origins="matched_origins" if from_source else "origins"),
    )
    cursor = tx.execute(
        statement,
        parameters(ctx, selection, grant=grant, identity=identity)
        | {"after": after, "limit": limit + 1, "expand": backward},
    )
    cursor.row_factory = dict_row
    rows = cursor.fetchall()
    if not rows and after:
        raise GrantError("cursor_expired")
    for domain in rows[0]["domains"] if rows else ():
        if domain != ctx.domain:
            require(
                tx, replace(ctx, domain=domain), Use("trace", Target(kind="domain"))
            )
    if rows:
        attach_combinations(tx, ctx, rows[:limit], rows[0]["domains"])
    for row in rows[:limit]:
        attach_evaluations(row["inputs"])
        lineage_members.attach_members(
            row["inputs"], row["proof"], path=selection.scope.path
        )
        lineage_members.finalize(row["inputs"])
    return {
        "direction": direction,
        "matched": rows[0]["matched"] if rows else 0,
        "cutoff": rows[0]["cutoff"]
        if rows
        else tx.execute("SELECT statement_timestamp()").fetchone()[0],
        "truncated": len(rows) > limit,
        "nextAfter": None,
        "items": [
            {
                "productionRef": r["ref"],
                "domain": r["domain"],
                "subject": r["subject"],
                "purpose": r["purpose"],
                "decisionRef": r["decision_id"],
                "producedAt": r["happened_at"],
                "output": r["output_key"],
                "result": r["result_id"],
                "content": r["content_id"],
                "adoptedResult": r["adopted_result"],
                "selection": r["selection"],
                "calculation": r["calculation_id"],
                "revisions": r["revisions"] or [],
                "combinations": r["combinations"],
                **(
                    {"combinationUses": r["combinationUses"]}
                    if "combinationUses" in r
                    else {}
                ),
                "inputs": r["inputs"],
            }
            for r in rows[:limit]
        ],
    }
