"""从交付记录回查当时的来源和依赖，无需读取正文或按现行模型重算。"""

from dataclasses import replace
from uuid import UUID

from psycopg.rows import dict_row

from . import ingestion, lineage_members, lineage_processing, storage
from .context import RequestContext
from .database import Database, Session
from .governance.impact import (
    Instruction,
    QualityStart,
    Scope,
    Selection,
    affected_scope,
    trace_item,
)
from .governance.policy import Target, Use
from .governance.quality import quality_item
from .governance.records import (
    Denied,
    GrantError,
    audit,
    authorized_transaction,
    decide_use,
    record_restriction,
    require,
    resume_trace,
)
from .model.descriptor import DataDescriptor, MappingBody
from .model.registry import get_revision, resolve_model, retirements
from .service import exchange, releases


def _locate(tx, ctx, selection, *, stop=False):
    start = selection.target
    domain = ingestion.domain_of(ctx)
    if start.kind in ("result", "computation", "calculation"):
        target = {
            "result": """SELECT t.descriptor,t.member_count FROM computation.result t
                JOIN model.domain d ON d.id=t.domain_id""",
            "computation": """SELECT 1 FROM computation.definition t
                JOIN model.domain d ON d.id=t.domain_id""",
            "calculation": """SELECT 1 FROM computation.revision t
                JOIN computation.definition c ON c.ref=t.definition_id
                JOIN model.domain d ON d.id=c.domain_id""",
        }[start.kind]
        row = tx.execute(
            target
            + " WHERE t.ref=%s AND d.organization=%s AND d.domain_key=%s"
            + (" FOR UPDATE OF t" if stop else ""),
            (start.ref, domain.organization, domain.key),
        ).fetchone()
        if not row:
            raise GrantError("not_found")
        if start.kind != "result":
            return selection.scope, []
        return affected_scope(
            selection.scope, DataDescriptor.model_validate(row[0]), row[1]
        )
    if start.kind in ("dataset", "content"):
        if start.kind == "dataset":
            dataset = storage.dataset(tx, domain, start.ref, change=stop)
            if not selection.scope.path:
                return affected_scope(selection.scope, None, None)
            # 字段可能仅存在于某一历史模型。按已知最精确的路径清查，不能用登记版扩大撤回范围。
            revisions = {dataset.model_revision} | {
                row[0]
                for row in tx.execute(
                    "SELECT DISTINCT model_revision FROM storage.revision WHERE dataset_id=%s",
                    (start.ref,),
                )
            }
            scopes = (
                affected_scope(
                    selection.scope,
                    resolve_model(tx, domain, revision=ref).descriptor,
                    None,
                )
                for ref in revisions
            )
            return max(scopes, key=lambda pair: len(pair[0].path or ()))
        else:
            _, revision, received, _ = storage.content_target(
                tx, domain, start.ref, stop=stop
            )
        model = (
            resolve_model(tx, domain, revision=revision)
            if selection.scope.path
            else None
        )
        return affected_scope(
            selection.scope, model.descriptor if model else None, received
        )
    contract, received = ingestion.locate_origin(
        tx, domain, start.kind, start.ref, start.binding, stop=stop
    )
    descriptor = (
        ingestion.inspect_input(tx, domain, contract).descriptor
        if selection.scope.path
        else None
    )
    return affected_scope(selection.scope, descriptor, received)


# 由同一条语句确定清查截止视图、总量和本页。窗口计数先于显示范围。
_HISTORY = (
    lineage_processing.DELIVERY_GRAPH
    + lineage_processing.FILE_COORDINATES
    + """
, matched_paths AS (
    SELECT h.id,i.role_key,i.ordinal,i.content_id,r.dataset_id,h.recipient,i.port,
           h.query_basis->>'processing' AS processing,issuer.domain_key AS delivery_domain,
           g.domain_key AS owner_domain,source_domain.domain_key AS input_domain,s.received_at,
           i.input_scope->'timeBasis' AS basis,r.previous_id,r.correction_id,r.model_revision AS content_model,prior.model_revision AS prior_model,
           i.input_scope->'selection' AS selection,i.input_scope->'offset' AS start_at,
           s.source_id,s.binding_revision,b.contract_revision,s.id AS submission,p,
           CASE WHEN p ? 'membership' THEN jsonb_build_object(
               'role','membership','ordinal',p->'ordinal',
               'content',coalesce(i.input_scope#>>'{timeBasis,content}',i.content_id::text),
               'grant',a.details->'membership'->(p->>'submission'))
               ELSE a.details->'sources'->((p->>'index')::int) END AS part
    FROM service.handoff h JOIN service.delivery_input i ON i.delivery_id=h.id
    JOIN governance.audit issuer ON issuer.id=h.disclosure_id
    JOIN governance.audit a ON a.id=i.read_decision
    JOIN governance.grant_record g ON g.id=a.grant_id
    LEFT JOIN storage.revision r ON r.id=i.content_id
    LEFT JOIN storage.dataset ds ON ds.id=r.dataset_id
    LEFT JOIN model.domain source_domain ON source_domain.id=ds.domain_id
    LEFT JOIN service.selection sel ON sel.id=h.selection_id
    LEFT JOIN storage.revision prior ON prior.id=r.previous_id
    LEFT JOIN calculation_inputs picked ON (picked.id,picked.role_key,picked.ordinal)=(h.id,i.role_key,i.ordinal)
    CROSS JOIN LATERAL (
        SELECT value AS p FROM jsonb_array_elements(coalesce(i.input_scope->'paths',
            jsonb_build_array(jsonb_build_object('positions',i.input_scope->'positions','dependencies',i.dependencies))))
        UNION ALL
        SELECT jsonb_build_object('membership',mb.membership,'submission',mb.submission_id,
            'ordinal',row_number() OVER (ORDER BY mb.submission_id)-1,
            'positions',mb.positions,'logical','[]'::jsonb,'dependencies','[]'::jsonb)
        FROM storage.membership_basis(coalesce((i.input_scope#>>'{timeBasis,content}')::uuid,i.content_id),
            (i.input_scope#>>'{timeBasis,validAt}')::timestamptz) mb
        WHERE i.content_id IS NOT NULL AND %(path)s::text[] IS NULL
          AND NOT EXISTS (SELECT FROM service.delivery_input earlier
              WHERE earlier.delivery_id=i.delivery_id AND earlier.role_key=i.role_key
                AND earlier.ordinal<i.ordinal AND earlier.input_scope#>>'{timeBasis,selection}'
                    =i.input_scope#>>'{timeBasis,selection}')
    ) paths
    LEFT JOIN storage.source_part sp ON sp.revision_id=i.content_id
        AND sp.role_key=a.details->'sources'->((p->>'index')::int)->>'role'
        AND sp.ordinal=(a.details->'sources'->((p->>'index')::int)->>'ordinal')::int
    JOIN ingestion.submission s ON s.id=coalesce(i.submission_id,sp.submission_id,(p->>'submission')::uuid)
    JOIN ingestion.binding b ON (b.source_id,b.revision)=(s.source_id,s.binding_revision)
    WHERE g.organization=%(org)s AND (g.domain_key=%(domain)s OR source_domain.domain_key=%(domain)s
        OR picked.id IS NOT NULL
        OR EXISTS (SELECT FROM inspected_delivery inspected WHERE inspected.id=h.id))
      AND %(target_kind)s<>'result'
      AND (%(target_kind)s NOT IN ('calculation','computation','combination_grant','identity_decision')
           OR picked.id IS NOT NULL)
      AND NOT (coalesce(sp.member_count=0,false) AND coalesce(s.change->>'action','') IN ('remove','replace'))
      AND (%(release)s::uuid IS NULL OR sel.release_id=%(release)s)
      AND (%(supply_selection)s::uuid IS NULL OR h.selection_id=%(supply_selection)s)
      AND (%(mapping)s::uuid IS NULL OR picked.id IS NOT NULL
           OR (i.mapping_revision=%(mapping)s AND %(identity)s::uuid IS NULL
               AND (%(grant)s::uuid IS NULL OR i.mapping_grant=%(grant)s)))
      AND (%(dataset)s::uuid IS NULL OR r.dataset_id=%(dataset)s)
      AND (%(content)s::uuid IS NULL OR i.content_id=%(content)s)
      AND (%(submission)s::uuid IS NULL OR s.id=%(submission)s)
      AND (%(source)s::uuid IS NULL OR s.source_id=%(source)s)
      AND (%(binding)s::bigint IS NULL OR s.binding_revision=%(binding)s)
      AND (%(delivery)s::uuid IS NULL OR h.id=%(delivery)s)
      AND (%(subject)s::text IS NULL OR g.subject=%(subject)s OR
           (%(dataset)s::uuid IS NULL AND %(content)s::uuid IS NULL AND a.details->>'processor'=%(subject)s))
      AND (%(purpose)s::text IS NULL OR h.purpose=%(purpose)s)
      AND (%(position)s::bigint IS NULL OR
           (CASE WHEN %(content)s::uuid IS NULL THEN p->'positions' ELSE p->'logical' END)
              @> jsonb_build_array(%(position)s::bigint))
      AND (%(path)s::text[] IS NULL OR EXISTS (
           SELECT 1 FROM jsonb_array_elements(p->'dependencies') leaf
           WHERE (ARRAY(SELECT jsonb_array_elements_text(leaf)))[:cardinality(%(path)s::text[])] = %(path)s::text[]))
), relevant AS (
    SELECT id,recipient,role_key,ordinal FROM matched_paths
    UNION ALL
    SELECT d.id,d.recipient,d.role_key,d.ordinal FROM derived d
    WHERE (%(delivery)s::uuid IS NULL OR d.id=%(delivery)s)
      AND NOT EXISTS (SELECT FROM matched_paths m
        WHERE (m.id,m.role_key,m.ordinal)=(d.id,d.role_key,d.ordinal))
), groups AS (
    SELECT id,recipient,count(DISTINCT (role_key,ordinal)) AS inputs,count(*) AS contributions
    FROM relevant GROUP BY id,recipient
    UNION ALL
    -- 常量端没有输入。只可按交接标识在签发域内反查，不能附到任意来源上。
    SELECT h.id,h.recipient,0,0 FROM service.handoff h
    JOIN governance.audit a ON a.id=h.disclosure_id
    WHERE (%(delivery)s::uuid IS NULL OR h.id=%(delivery)s)
      AND (%(target_kind)s='delivery' OR EXISTS(SELECT FROM calculation_outputs c WHERE c.id=h.id))
      AND h.query_basis->>'processing' IS NOT NULL
      AND a.identity_context->>'organization'=%(org)s AND a.domain_key=%(domain)s
      AND NOT EXISTS (SELECT FROM relevant v WHERE v.id=h.id)
      AND (NOT EXISTS (SELECT FROM service.delivery_input i WHERE i.delivery_id=h.id)
        OR EXISTS (SELECT FROM calculation_outputs c WHERE c.id=h.id))
), file_paths AS (
    SELECT id,role_key,ordinal,part,p,false AS inherited,NULL::int AS translated,true AS same_paths FROM matched_paths
    UNION ALL
    SELECT d.id,d.role_key,d.ordinal,NULL,segment,d.inherited AND t.position IS NULL,t.position,
        coalesce(t.same_paths,true)
    FROM derived d JOIN service.handoff h ON h.id=d.id AND h.file_manifest IS NOT NULL
    JOIN service.delivery_input i ON (i.delivery_id,i.role_key,i.ordinal)=(d.id,d.role_key,d.ordinal)
    LEFT JOIN translated t ON d.inherited AND t.destination=coalesce(to_jsonb(d.producer),
        jsonb_build_array(true,d.id,d.role_key,d.ordinal,'[]'::jsonb))
    CROSS JOIN LATERAL jsonb_array_elements(i.input_scope->'paths') segment
    WHERE segment ? 'computed'
), file_positions AS (
    -- 按角色独立求相交范围，再把输出位置换成整笔文件内的卷号。
    SELECT m.id,m.role_key,m.ordinal,pos,(pos / (h.file_manifest->>'membersPerVolume')::bigint)::int AS volume,
        %(position)s::bigint IS NOT NULL AND (m.inherited OR
            (m.translated IS NOT NULL AND NOT m.same_paths AND criteria.indirect)) AS uncertain
    FROM file_paths m
    JOIN service.handoff h ON h.id=m.id AND h.file_manifest IS NOT NULL
    JOIN service.delivery_input i ON (i.delivery_id,i.role_key,i.ordinal)=(m.id,m.role_key,m.ordinal)
    JOIN governance.audit ar ON ar.id=i.read_decision
    JOIN governance.grant_record gr ON gr.id=ar.grant_id
    LEFT JOIN governance.grant_record pg ON pg.id=(m.part->>'grant')::uuid
    CROSS JOIN LATERAL (SELECT EXISTS (
        SELECT FROM jsonb_array_elements(
            coalesce(gr.permissions->'internal','[]') || coalesce(pg.permissions->'internal','[]')
            || jsonb_build_array(coalesce(i.input_scope->'query',h.query_basis)->'predicate')
        ) c WHERE m.p->'dependencies' @> jsonb_build_array(c->'path')
        AND (NOT m.same_paths OR %(path)s::text[] IS NULL OR
            (ARRAY(SELECT jsonb_array_elements_text(c->'path')))[:cardinality(%(path)s::text[])]=%(path)s::text[])
    ) AS indirect) criteria
    LEFT JOIN LATERAL service.affected_outputs(m.p,i.input_scope,h.output_basis,m.role_key,m.ordinal,
        coalesce(m.translated,%(position)s::bigint),m.translated IS NOT NULL OR %(content)s::uuid IS NOT NULL,
        m.inherited OR criteria.indirect) pos ON true
    WHERE %(narrow)s AND (h.file_manifest->>'members')::bigint>0
), attempts AS (
    SELECT f.delivery_id,f.volume,max(f.confirmed_at) AS at,
        bool_or(f.confirmed_at IS NULL AND (f.interruption IS NULL OR f.interruption='body_unknown')) AS pending
    FROM service.file_attempt f
    WHERE EXISTS (SELECT FROM file_positions m WHERE (m.id,m.volume)=(f.delivery_id,f.volume))
    GROUP BY f.delivery_id,f.volume
), observed AS (
    -- 未能定位到行的端，只有其候选卷全部已发，才能确认该端完整发出。
    SELECT m.*,f.at,f.pending,
        m.uncertain AND bool_or(f.at IS NULL) OVER (PARTITION BY m.id,m.role_key,m.ordinal) AS unresolved
    FROM file_positions m LEFT JOIN attempts f ON (m.id,m.volume)=(f.delivery_id,f.volume)
), areas AS (
    SELECT id,max(at) FILTER (WHERE NOT unresolved) AS confirmed_at,
        bool_or(coalesce(pending,false)) AS pending,
        bool_or(unresolved AND at IS NOT NULL) AS unknown_position,
        array_agg(DISTINCT pos) FILTER (WHERE pos IS NOT NULL AND NOT unresolved) AS indexes,
        array_agg(DISTINCT volume) FILTER (WHERE volume IS NOT NULL) AS volumes
    FROM observed GROUP BY id
), related AS (
    SELECT g.*, CASE WHEN a.id IS NULL THEN t.confirmed_at ELSE a.confirmed_at END AS confirmed_at,
        CASE WHEN a.id IS NULL THEN t.pending ELSE a.pending OR a.unknown_position END AS pending,
        a.unknown_position,
        CASE WHEN a.id IS NOT NULL THEN coalesce(a.indexes,'{}') END AS indexes,
        CASE WHEN a.id IS NOT NULL THEN coalesce(a.volumes,'{}') END AS volumes
    FROM groups g JOIN service.transmission t ON t.id=g.id LEFT JOIN areas a ON a.id=g.id
), proofs AS (
    SELECT DISTINCT ON (v.delivery_id) v.delivery_id,v.decision_id,v.observed_at,v.outcome,v.evidence,v.outstanding
    FROM governance.disposition v JOIN related d ON d.id=v.delivery_id JOIN governance.audit a ON a.id=v.decision_id
    WHERE v.restriction_id=%(withdrawal)s AND v.observed_at>=d.confirmed_at
    ORDER BY v.delivery_id,v.observed_at DESC,a.happened_at DESC
), totals AS (
    SELECT ARRAY(SELECT DISTINCT key FROM matched_paths m CROSS JOIN LATERAL
        unnest(ARRAY[m.input_domain,m.owner_domain,m.delivery_domain]) key
        WHERE key IS NOT NULL AND (m.port IS NOT NULL OR m.processing IS NOT NULL)
        UNION SELECT delivery_domain FROM derived UNION SELECT input_domain FROM derived
        UNION SELECT i.domain FROM consumed i JOIN derived v ON
           (v.id,v.role_key,v.ordinal)=(i.ref,i.root_role,i.root_ordinal) WHERE i.is_delivery
        UNION SELECT i.domain FROM consumed i JOIN affected f ON f.ref=i.ref WHERE NOT i.is_delivery
        UNION SELECT p.domain FROM affected f JOIN products p ON p.ref=f.ref) AS domains,
        count(*) AS matched,count(a.confirmed_at) AS provided,
        count(*) FILTER (WHERE v.outcome='erased' AND v.outstanding IS NULL) AS verified,
        count(*) FILTER (WHERE a.confirmed_at IS NULL AND NOT a.pending) AS not_sent,
        count(*) FILTER (WHERE a.pending) AS unconfirmed,
        count(DISTINCT a.recipient) AS recipients,sum(inputs) AS inputs,sum(contributions) AS contributions
    FROM related a LEFT JOIN proofs v ON v.delivery_id=a.id
), page AS (
    SELECT id,confirmed_at,pending,indexes,volumes,unknown_position FROM related WHERE (%(after)s::uuid IS NULL OR id>%(after)s)
    ORDER BY id LIMIT %(limit)s
), detail AS (
    SELECT m.id,array_agg(DISTINCT m.content_id) AS contents,
        jsonb_agg((m.p-'index') || m.part ||
            jsonb_strip_nulls(jsonb_build_object('receivedAt',CASE WHEN m.port IS NOT NULL OR m.processing IS NOT NULL THEN m.received_at END,'inputRole',CASE WHEN m.port IS NOT NULL OR m.processing IS NOT NULL THEN m.role_key END,'previousContent',m.previous_id,'correction',m.correction_id,
                'contentModelRevision',CASE WHEN m.prior_model<>m.content_model OR m.basis IS NOT NULL THEN m.content_model END,
                'previousModelRevision',CASE WHEN m.prior_model<>m.content_model THEN m.prior_model END)) ||
            CASE WHEN m.basis IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('timeBasis',m.basis) END ||
            jsonb_build_object(
            'inputOrdinal',m.ordinal,'selection',m.selection,'offset',m.start_at,
            'submission',m.submission,'source',m.source_id,'binding',m.binding_revision,'contractRevision',m.contract_revision,
            'internal',ARRAY(SELECT c-'value' FROM jsonb_array_elements(pg.permissions->'internal') c))
            ORDER BY m.role_key,m.ordinal,(m.p->>'index')::int) AS parts
    FROM page JOIN matched_paths m ON m.id=page.id
    LEFT JOIN governance.grant_record pg ON pg.id=(m.part->>'grant')::uuid
    WHERE m.content_id IS NOT NULL GROUP BY m.id
), processed AS (
    -- 按实际角色与序号取一次输入。窄范围不打开同一交接中的无关端、输入或来源。
    SELECT DISTINCT m.id,m.role_key,m.ordinal,d.producer,coalesce(d.inherited,false) AS inherited
    FROM page JOIN relevant m ON page.id=m.id
    JOIN service.handoff h ON h.id=m.id
    LEFT JOIN derived d ON (m.id,m.role_key,m.ordinal)=(d.id,d.role_key,d.ordinal)
    WHERE h.query_basis->>'processing' IS NOT NULL OR d.id IS NOT NULL
), processed_inputs AS (
    SELECT x.delivery_id AS id, jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
        'role',x.role_key,'ordinal',x.ordinal,'domain',a.domain_key,'subject',g.subject,
        'readDecision',x.read_decision,'grant',a.grant_id,'processor',a.details->>'processor',
        'modelRevision',coalesce((x.input_scope->>'readerRevision')::uuid,x.model_revision),
        'source',s.source_id,'binding',s.binding_revision,'contractRevision',x.contract_revision,
        'submission',x.submission_id,'dataset',r.dataset_id,'content',x.content_id,
        'result',x.result_id,'producer',p.producer,'inherited',p.inherited,
        'segment',x.input_scope->'segment','inputOrdinal',x.input_scope->'ordinal',
        'readPositions',CASE WHEN %(decisions)s THEN x.input_scope->'readPositions' END,
        '_readOrdinals',CASE WHEN %(decisions)s THEN x.input_scope->'readOrdinals' END,
        'evaluation',CASE WHEN %(expand)s AND x.input_scope ? 'evaluation' THEN jsonb_build_object(
            'output',x.input_scope#>'{evaluation,output}','revisions',x.input_scope#>'{evaluation,revisions}',
            'count',x.input_scope#>'{evaluation,count}','coverage',x.input_scope#>'{evaluation,coverage}',
            '_combinations',x.input_scope#>'{evaluation,combinations}',
            '_proof',(x.input_scope->'evaluation')-'inputs'-'binding',
            'inputs','[]'::jsonb) END,
        '_children',n.details,
        'selection',x.input_scope->'selection','coverage',x.input_scope->'coverage',
        'positions',CASE WHEN %(decisions)s THEN x.input_scope->'positions' END,
        'dependencies',x.dependencies,'predicateIndex',a.details->'predicate',
        'predicate',(g.permissions->'filters'->((a.details->>'predicate')::int))-'value',
        'internal',ARRAY(SELECT c-'value' FROM jsonb_array_elements(g.permissions->'internal') c),
        'outputs',coalesce((
            SELECT jsonb_agg(jsonb_build_object('key',o.output_key,'disclosureDecision',o.disclosure_id,
                'dependencies',o.dependencies) ORDER BY o.output_key)
            FROM service.output_input o WHERE (o.delivery_id,o.role_key,o.ordinal)=(p.id,p.role_key,p.ordinal)
        ),'[]'::jsonb)
    )) ORDER BY x.role_key,x.ordinal) AS entries
    FROM processed p
    JOIN service.delivery_input x ON (x.delivery_id,x.role_key,x.ordinal)=(p.id,p.role_key,p.ordinal)
    JOIN governance.audit a ON a.id=x.read_decision
    JOIN governance.grant_record g ON g.id=a.grant_id
    LEFT JOIN ingestion.submission s ON s.id=x.submission_id
    LEFT JOIN storage.revision r ON r.id=x.content_id
    LEFT JOIN nested n ON n.is_delivery AND (n.ref,n.root_role,n.root_ordinal)=(p.id,p.role_key,p.ordinal)
    GROUP BY x.delivery_id
), processed_outputs AS (
    SELECT o.delivery_id AS id,jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
        'key',o.output_key,'disclosureDecision',o.disclosure_id,'members',o.supplied->'members',
        'mode',o.supplied->'mode','coverage',o.supplied->'coverage','truncated',o.supplied->'truncated',
        '_fields',o.supplied->'fields',
        'combinations',ARRAY(SELECT c.decision_id FROM service.output_combination c
            WHERE c.delivery_id=o.delivery_id AND c.output_key=o.output_key ORDER BY c.decision_id)
    )) ORDER BY o.output_key) AS entries
    FROM page JOIN service.output_scope o ON o.delivery_id=page.id
    WHERE %(delivery)s::uuid IS NOT NULL OR EXISTS (
        SELECT FROM calculation_outputs c WHERE c.id=o.delivery_id AND c.output_key=o.output_key
    ) OR EXISTS (
        SELECT FROM service.output_input x JOIN processed p
          ON (x.delivery_id,x.role_key,x.ordinal)=(p.id,p.role_key,p.ordinal)
        WHERE x.delivery_id=o.delivery_id AND x.output_key=o.output_key
          AND (p.inherited OR (%(target_kind)s NOT IN (
              'computation','calculation','mapping','combination_grant','identity_decision') AND (
              %(path)s::text[] IS NULL OR EXISTS (
              SELECT FROM jsonb_array_elements(x.dependencies) leaf
              WHERE (ARRAY(SELECT jsonb_array_elements_text(leaf)))[:cardinality(%(path)s::text[])]=%(path)s::text[])))))
    GROUP BY o.delivery_id
)
SELECT page.*, totals.*,h.selection_id,sel.release_id,sel.target_kind,sel.target_id,sel.scope_key,sel.effective_at,
       processed_inputs.entries AS processed_inputs,processed_outputs.entries AS processed_outputs,
       CASE WHEN %(delivery)s::uuid IS NOT NULL AND %(decisions)s AND h.query_basis->>'processing'='search'
       THEN (
           SELECT jsonb_strip_nulls(jsonb_build_object(
               'modelRevision',b.model_revision,'space',b.space_id,
               'scheme',b.scheme-'media','mediaKind',b.scheme#>'{media,kind}',
               'ranking',h.query_basis#>'{basis,ranking}','counts',h.query_basis#>'{basis,counts}',
               'limit',h.query_basis#>'{basis,limit}','after',h.query_basis#>'{basis,after}',
               'encoder',CASE WHEN space.id IS NOT NULL THEN jsonb_build_object(
                    'model',space.definition->'model','version',space.definition->'version',
                    'contentEncoder',space.definition->'contentEncoder','queryEncoder',space.definition->'queryEncoder',
                    'preprocessing',space.definition->'preprocessing','dimensions',space.definition->'dimensions',
                    'dataType',space.definition->'dataType','normalization',space.definition->'normalization') END
           ))
           FROM storage.search_build b LEFT JOIN storage.search_space space ON space.id=b.space_id
           WHERE b.id=(h.query_basis#>>'{basis,build}')::uuid
       ) END AS retrieval,
       CASE WHEN %(delivery)s::uuid IS NOT NULL AND %(decisions)s AND h.query_basis->>'processing'='search'
       THEN coalesce((
           SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
               'rank',hit->'rank','unit',u.unit_no,'record',u.record_no,
               'start',u.start_char,'end',u.end_char,'origins',(
                   SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
                       'submission',src.submission_id,'content',src.content_id,
                       'producer',p.ref,'position',src.source_position,
                       'paths',src.paths,'representation',orig.id,'volume',orig.volume,
                       'member',src.source_position-orig.first_member
                   )) ORDER BY src.contributor)
                   FROM storage.search_origin src
                   LEFT JOIN computation.production p ON p.content_id=src.content_id
                   LEFT JOIN LATERAL (
                       SELECT o.id,o.volume,o.first_member FROM storage.original o
                       JOIN storage.representation r ON r.id=o.representation_id
                       WHERE r.submission_id=src.submission_id
                         AND src.source_position>=o.first_member
                         AND src.source_position<o.first_member+o.members
                   ) orig ON true
                   WHERE src.build_id=u.build_id AND src.record_no=u.record_no
               )
           )) ORDER BY (hit->>'rank')::bigint)
           FROM jsonb_array_elements(h.query_basis#>'{basis,outputs}') hit
           JOIN storage.search_unit u ON u.build_id=(h.query_basis#>>'{basis,build}')::uuid
               AND u.unit_no=(hit->>'unit')::bigint
       ),'[]'::jsonb) END AS search_hits,
       h.calculation_id,issuer.identity_context->>'subject' AS issuing_subject,
       rel.service_version,rel.asset_version,sel.decision_id,z.effective_at AS stopped_at,
       z.decision_id AS stop_decision,z.allow_prepared,stop_a.restriction_id AS stop_restriction,
       CASE WHEN h.selection_id IS NOT NULL THEN (
         SELECT jsonb_agg(jsonb_build_object('role',x.role_key,'ordinal',x.ordinal,'port',x.port,
             'modelRevision',x.model_revision,'readDecision',x.read_decision,'disclosureDecision',x.disclosure_id,
             'mapping',x.mapping_revision,'mappingGrant',x.mapping_grant,'dataset',sx.dataset_id,'content',x.content_id,
             'carriers',x.input_scope->'carriers','query',x.input_scope->'query','output',x.input_scope->'output')
             ORDER BY x.role_key,x.ordinal)
         FROM service.delivery_input x JOIN storage.revision sx ON sx.id=x.content_id
         WHERE x.delivery_id=h.id AND EXISTS (SELECT FROM relevant z WHERE z.id=x.delivery_id
            AND z.role_key=x.role_key AND z.ordinal=x.ordinal)) END AS ports,
       v.decision_id AS verification,v.outcome,v.evidence AS material,v.outstanding,v.observed_at,
       h.interruption,rev.dataset_id,CASE WHEN processed_inputs.entries IS NOT NULL THEN ARRAY(
          SELECT DISTINCT x.content_id FROM service.delivery_input x JOIN relevant z
          ON (x.delivery_id,x.role_key,x.ordinal)=(z.id,z.role_key,z.ordinal)
          WHERE x.delivery_id=h.id AND x.content_id IS NOT NULL ORDER BY x.content_id)
          ELSE detail.contents END AS contents,detail.parts,
       CASE WHEN h.file_manifest IS NOT NULL AND %(decisions)s THEN (
           SELECT jsonb_agg(jsonb_build_object('number',e.volume,'role',e.role_key,
               'ordinal',e.ordinal,'grant',e.grant_id,'readDecision',e.read_decision,
               'disclosureDecision',e.disclosure,'confirmedAt',e.confirmed_at,
               'interruption',e.interruption,'attempt',e.attempt,
               'sources',e.read_basis->'sources','membership',e.read_basis->'membership')
               ORDER BY e.happened_at,e.attempt,e.role_key,e.ordinal)
           FROM service.attempt_evidence e
           WHERE e.delivery_id=h.id AND EXISTS (
               SELECT FROM relevant m WHERE m.id=e.delivery_id
                   AND m.role_key=e.role_key AND m.ordinal=e.ordinal)
       ) END AS decisions,
       h.file_manifest,CASE WHEN h.file_manifest IS NOT NULL THEN service.file_progress(h.id) END AS volume_facts,
       h.output_basis->'ports' AS port_counts,
       r.details->>'processor' AS processor,h.output_basis->'duplicates' AS duplicates, statement_timestamp() AS cutoff, h.recipient,h.purpose,h.authorized_at,h.sending_at,
       coalesce(d.body_bytes,h.observed_bytes) AS observed_bytes,
       i.role_key,i.ordinal,i.submission_id,i.contract_revision,coalesce((i.input_scope->>'readerRevision')::uuid,i.model_revision) AS model_revision,
       s.source_id,s.binding_revision,i.input_scope - 'physical' AS input_scope,i.dependencies,i.read_decision,
       h.disclosure_id,h.query_basis,h.output_basis->'origins' AS origins,
       h.output_basis->'positions' AS positions,
       coalesce(jsonb_array_length(h.output_basis->'positions'),(h.output_basis->>'members')::int) AS output_count,
       h.output_basis->'truncated' AS truncated,
       h.output_basis->'descriptor'->'ordered' AS ordered,
       coalesce(h.output_basis->'descriptor'->>'coverage',h.output_basis->>'coverage') AS coverage,
       r.grant_id,r.details->'predicate' AS predicate_index,g.subject,
       ARRAY(SELECT c-'value' FROM jsonb_array_elements(g.permissions->'internal') c) AS internal
FROM page CROSS JOIN totals JOIN service.handoff h ON h.id=page.id
JOIN governance.audit issuer ON issuer.id=h.disclosure_id
LEFT JOIN detail ON detail.id=page.id
LEFT JOIN processed_inputs ON processed_inputs.id=page.id
LEFT JOIN processed_outputs ON processed_outputs.id=page.id
LEFT JOIN proofs v ON v.delivery_id=page.id
LEFT JOIN LATERAL (SELECT * FROM service.delivery_input
    WHERE delivery_id=h.id AND h.query_basis->>'processing' IS NULL ORDER BY ordinal,role_key LIMIT 1) i ON true
LEFT JOIN service.selection sel ON sel.id=h.selection_id
LEFT JOIN service.release rel ON rel.id=sel.release_id
LEFT JOIN service.supply_stop z ON z.selection_id=sel.id
LEFT JOIN governance.audit stop_a ON stop_a.id=z.decision_id
LEFT JOIN storage.revision rev ON rev.id=i.content_id
LEFT JOIN ingestion.submission s ON s.id=i.submission_id
LEFT JOIN governance.audit r ON r.id=i.read_decision
LEFT JOIN governance.grant_record g ON g.id=r.grant_id
LEFT JOIN service.delivery d ON d.id=h.id
ORDER BY page.id
"""
)


def _history(
    tx: Session,
    ctx: RequestContext,
    selection,
    granularity,
    limit,
    after,
    *,
    withdrawal=None,
    delivery=None,
    grant=None,
    identity=None,
):
    start, scope = selection.target, selection.scope
    cursor = tx.execute(
        _HISTORY,
        {
            **lineage_processing.parameters(
                ctx, selection, grant=grant, identity=identity
            ),
            "source": None,
            "submission": None,
            "dataset": None,
            "content": None,
            "delivery": delivery,
            "withdrawal": withdrawal,
            "narrow": start.kind
            in ("submission", "source", "dataset", "content", "mapping", "result"),
            "decisions": granularity == "member",
            "expand": start.kind == "delivery" and granularity == "member",
            "release": None,
            "supply_selection": None,
            "mapping": None,
            start.kind: start.ref,
            "after": after,
            "limit": limit + 1,
        },
    )
    cursor.row_factory = dict_row
    rows = cursor.fetchall()
    for domain in (set(rows[0]["domains"]) if rows else set()) - {ctx.domain}:
        require(tx, replace(ctx, domain=domain), Use("trace", Target(kind="domain")))
    if not rows:
        if start.kind == "delivery":
            raise GrantError("not_found")
        if after is not None:
            raise GrantError("cursor_expired")
    matched, provided, unsent = (
        (rows[0][k] for k in ("matched", "provided", "not_sent")) if rows else (0, 0, 0)
    )
    if rows and granularity != "inventory":
        lineage_processing.attach_combinations(
            tx,
            ctx,
            [port for row in rows[:limit] for port in row["processed_outputs"] or ()],
            rows[0]["domains"],
        )
    for row in rows[:limit]:
        lineage_processing.attach_evaluations(row["processed_inputs"])
        query = row["query_basis"]
        for output in row["processed_outputs"] or ():
            fields = output.pop("_fields", None)
            if (
                granularity == "member"
                and query.get("processing") == "calculation"
                and query.get("evidence")
            ):
                lineage_members.attach_members(
                    row["processed_inputs"],
                    query["evidence"].get(output["key"]),
                    output["members"],
                    path=scope.path,
                    output=output["key"],
                    fields=fields,
                )
        lineage_members.finalize(row["processed_inputs"])
        if row["file_manifest"]:
            row["file"] = exchange.progress(row["file_manifest"], row["volume_facts"])
            del row["file"]["documentSha256"]
            if row["decisions"]:
                row["file"]["decisions"] = row["decisions"]
            if row["indexes"] is not None:
                exchange.restrict_progress(row)
    return {
        "cutoff": rows[0]["cutoff"]
        if rows
        else tx.execute("SELECT statement_timestamp()").fetchone()[0],
        "matched": matched,
        **{
            key: rows[0][key] if rows else 0
            for key in ("recipients", "inputs", "contributions")
        },
        "provided": provided,
        **(
            {"pendingExternal": provided - (rows[0]["verified"] if rows else 0)}
            if withdrawal
            else {}
        ),
        "notSent": unsent,
        "unconfirmed": rows[0]["unconfirmed"] if rows else 0,
        "items": [trace_item(row, scope.path, granularity) for row in rows[:limit]],
        "truncated": len(rows) > limit,
        "nextAfter": None,
    }


def _mapping(tx, ctx, ref, *, stop=False):
    rev = get_revision(tx, ingestion.domain_of(ctx), ref, change=stop)
    if not rev.issued or not isinstance(rev.draft.body, MappingBody):
        raise GrantError("not_found")
    body = rev.draft.body
    if not stop:
        for domain in sorted({body.source.domain, body.target.domain} - {ctx.domain}):
            require(
                tx, replace(ctx, domain=domain), Use("trace", Target(kind="domain"))
            )
    return body


def _relations(tx, ctx, selection, limit, after, grant, identity):
    """查签发绑定和原准入。只列关系引用，身份结论和依据仍须通过双端身份查证。"""
    ref, scope = selection.target.ref, selection.scope
    body = _mapping(tx, ctx, ref)
    domains = {body.source.domain, body.target.domain}
    # 审计中还可能有错端、错向等未决尝试。只投影已核域内的记录，不返回内部键或谓词。
    cursor = tx.execute(
        """
        WITH evidence AS (
            SELECT id,happened_at,purpose,identity_context->>'subject' AS subject,
                   details->'combination' AS pair, details->'admission' AS verdict,
                   (details->>'validAt')::timestamptz AS at_point, details->'inputs' AS proofs
            FROM governance.audit
            WHERE action='combine' AND result IN ('allowed','unresolved')
              AND identity_context->>'organization'=%(org)s AND domain_key=%(domain)s
              AND target->>'ref'=%(revision)s AND details ? 'admission'
              AND details#>>'{combination,inputs,0,domain}'=ANY(%(domains)s)
              AND details#>>'{combination,inputs,1,domain}'=ANY(%(domains)s)
              AND (%(subject)s::text IS NULL OR identity_context->>'subject'=%(subject)s)
              AND (%(purpose)s::text IS NULL OR purpose=%(purpose)s)
              AND (%(grant)s::text IS NULL OR %(grant)s IN (details#>>'{inputs,0,grant}',details#>>'{inputs,1,grant}'))
              AND (%(identity)s::text IS NULL OR details#>>'{admission,identityDecision}'=%(identity)s)
        ), hits AS (
            SELECT *,count(*) OVER() AS matched, count(*) FILTER(WHERE (verdict->>'admitted')::boolean) OVER() AS admitted
            FROM evidence
        )
        SELECT h.*,g1.closed_at AS first_closed,g2.closed_at AS second_closed,
               EXISTS(SELECT FROM governance.identity_link l WHERE l.previous_id=(h.verdict->>'identityDecision')::uuid
                      AND l.valid @> h.at_point) AS replaced,statement_timestamp() AS cutoff
        FROM hits h
        JOIN governance.grant_record g1 ON g1.id=(h.proofs#>>'{0,grant}')::uuid
        JOIN governance.grant_record g2 ON g2.id=(h.proofs#>>'{1,grant}')::uuid
        WHERE (%(after)s::uuid IS NULL OR h.id>%(after)s)
        ORDER BY h.id LIMIT %(limit)s""",
        {
            "org": ctx.identity.organization,
            "domain": ctx.domain,
            "revision": str(ref),
            "domains": list(domains),
            "subject": scope.subject,
            "purpose": scope.purpose,
            "grant": str(grant) if grant else None,
            "identity": str(identity) if identity else None,
            "after": after,
            "limit": limit + 1,
        },
    )
    cursor.row_factory = dict_row
    rows = cursor.fetchall()
    if after and not rows:
        raise GrantError("cursor_expired")
    items = []
    for row in rows[:limit]:
        pair, verdict = row["pair"], row["verdict"]
        inputs = [
            {
                "domain": end["domain"],
                "role": end["role"],
                "ordinal": end["ordinal"],
                "revision": end["revision"],
                "target": end["target"]["ref"],
                "read": proof["read"],
                "grant": proof["grant"],
                "closedAt": closed,
                "contents": proof["contents"],
            }
            for end, proof, closed in zip(
                pair["inputs"],
                row["proofs"],
                (row["first_closed"], row["second_closed"]),
                strict=True,
            )
        ]
        items.append(
            dict(
                decision=row["id"],
                decidedAt=row["happened_at"],
                subject=row["subject"],
                purpose=row["purpose"],
                validAt=row["at_point"],
                scopeKey=pair["scopeKey"],
                targetGrain=pair["targetGrain"],
                inputs=inputs,
                identityReplaced=row["replaced"],
                **{
                    k: verdict[k]
                    for k in (
                        "mappingStatus",
                        "direction",
                        "identityDecision",
                        "admitted",
                        "requirements",
                    )
                },
            )
        )
    return {
        "mapping": ref,
        "bindings": [
            {
                "domain": e.domain,
                "role": e.role,
                "revision": e.revision,
                "grain": e.grain,
                "identity": e.identity,
            }
            for e in (body.source, body.target)
        ],
        "direction": body.direction,
        "scopeKey": body.scope_key,
        "validFrom": body.valid_from,
        "validUntil": body.valid_until,
        "purposes": body.purposes,
        "retirements": retirements(tx, ref),
        "cutoff": rows[0]["cutoff"]
        if rows
        else tx.execute("SELECT statement_timestamp()").fetchone()[0],
        "matched": rows[0]["matched"] if rows else 0,
        "admitted": rows[0]["admitted"] if rows else 0,
        "items": items,
        "truncated": len(rows) > limit,
        "nextAfter": None,
    }


def _page(
    tx,
    ctx,
    decision,
    selection,
    granularity,
    limit,
    after,
    fit,
    withdrawal=None,
    valid_at=None,
    known_at=None,
    grant=None,
    identity=None,
    deliveries=False,
    **extra,
):
    start = selection.model_dump(mode="json")
    relation = (
        selection.target.kind == "mapping"
        and not deliveries
        and granularity
        in (
            "relation",
            "inventory",
        )
    )
    if selection.target.kind == "mapping":
        if not relation:
            _mapping(tx, ctx, selection.target.ref)
        start.update(
            grant=str(grant) if grant else None,
            identity=str(identity) if identity else None,
            deliveries=deliveries,
        )
    if valid_at:
        start.update(
            validAt=valid_at.isoformat(),
            knownAt=known_at.isoformat() if known_at else None,
        )
    cursor = (
        resume_trace(tx, ctx, decision.grant_id, after, start, granularity, withdrawal)
        if after
        else None
    )
    result = (
        _relations(tx, ctx, selection, limit, cursor, grant, identity)
        if relation
        else _history(
            tx,
            ctx,
            selection,
            granularity,
            limit,
            cursor,
            withdrawal=withdrawal,
            grant=grant,
            identity=identity,
        )
    )
    if valid_at:
        result["sourceFact"] = ingestion.source_fact(
            tx, selection.target.ref, selection.scope.position, valid_at, known_at
        )
    if withdrawal and relation:
        result.update(withdrawalRef=withdrawal, **extra)
    elif withdrawal:
        result.update(
            withdrawalRef=withdrawal,
            pendingTransmission=result["unconfirmed"],
            **extra,
        )
    fit(result)
    resume = (
        str(result["items"][-1]["decision" if relation else "deliveryRef"])
        if result["truncated"]
        else None
    )
    token = audit(
        tx,
        ctx,
        Use("trace", Target(kind="domain")),
        "allowed",
        decision.grant_id,
        restriction=withdrawal,
        selection=start,
        granularity=granularity,
        resume=resume,
    )
    result["nextAfter"] = token if resume else None
    return result


def _quality_history(tx, ctx, decision, selection, limit, after, fit):
    """只走固定引用。治理历史可追关系，查看该数据集的总体和判定结果另核权限。"""
    target = selection.target
    row = tx.execute(
        """SELECT r.dataset_id,r.id,r.model_revision,r.scope_key,s.judgment_id,
                  ARRAY(SELECT submission_id FROM storage.source_part WHERE revision_id=r.id
                        UNION SELECT submission_id FROM storage.membership_basis(r.id)
                        ORDER BY submission_id LIMIT %s)
           FROM storage.revision r JOIN storage.dataset x ON x.id=r.dataset_id
           JOIN model.domain d ON d.id=x.domain_id
           LEFT JOIN storage.adoption s ON s.id=%s AND s.revision_id=r.id
           WHERE d.organization=%s AND d.domain_key=%s AND r.id=coalesce(
               %s::uuid,(SELECT revision_id FROM storage.adoption WHERE id=%s),
               (SELECT content_id FROM governance.judgment WHERE id=%s))""",
        (
            limit + 1,
            target.ref if target.kind == "selection" else None,
            ctx.identity.organization,
            ctx.domain,
            target.ref if target.kind == "content" else None,
            target.ref if target.kind == "selection" else None,
            target.ref if target.kind == "judgment" else None,
        ),
    ).fetchone()
    if not row:
        raise GrantError("not_found")
    dataset, content, model, scope, selected, sources = row
    try:
        grant = decide_use(
            tx,
            ctx,
            Use("verify_quality", Target(kind="dataset", ref=dataset)),
            ancestors=(content, model),
        ).grant_id
    except Denied:
        # 域级追溯权只覆盖关系，统计权限独立核定。
        grant = None
    start = selection.model_dump(mode="json") | {
        "qualityGrant": str(grant) if grant else None
    }
    cursor = (
        resume_trace(tx, ctx, decision.grant_id, after, start, "quality", None)
        if after
        else None
    )
    ref = selected if target.kind == "selection" else target.ref
    history = tx.execute(
        """SELECT statement_timestamp() AS cutoff,j.id AS judgment,j.kind,j.stage,a.purpose,j.assessed_at AS "assessedAt",
                  j.decision_id AS decision,j.requirement_id AS requirement,q.approval_id AS "ruleDecision",
                  a.identity_context->>'actor' AS actor,a.identity_context->>'subject' AS subject,a.grant_id AS grant,
                  s.id AS selection,s.effective_at AS "adoptedAt",
                  CASE WHEN j.kind='approval' THEN j.basis_id END AS assessment,
                  CASE WHEN j.kind='assessment' THEN coalesce(j.basis_id,ia.id) END AS approval,
                  j.observation->>'prior' AS prior,
                  CASE WHEN j.kind='assessment' THEN coalesce((j.observation->>'evidence_ref')::uuid,j.id) END AS evidence,
                  CASE WHEN %(summary)s THEN j.verdict END AS verdict,
                  CASE WHEN %(summary)s THEN j.observation - 'gaps' - 'exceptions' END AS observation,
                  CASE WHEN %(summary)s THEN q.rules->'quality' END AS rules
           FROM governance.judgment j
           JOIN governance.audit a ON a.id=j.decision_id
           JOIN storage.requirement q ON q.id=j.requirement_id
           LEFT JOIN storage.adoption s ON s.revision_id=j.content_id AND s.judgment_id=j.id
           LEFT JOIN governance.judgment ia ON ia.content_id=j.content_id
             AND ia.kind='approval' AND ia.decision_id=j.decision_id AND ia.basis_id=j.id
           WHERE j.content_id=%(content)s AND (%(all)s OR j.id=%(ref)s)
             AND (%(purpose)s::text IS NULL OR a.purpose=%(purpose)s)
             AND (%(cursor)s::uuid IS NULL OR (j.assessed_at,j.id) <
               (SELECT assessed_at,id FROM governance.judgment WHERE id=%(cursor)s))
           ORDER BY j.assessed_at DESC,j.id DESC LIMIT %(limit)s""",
        {
            "content": content,
            "all": target.kind == "content",
            "ref": ref,
            "purpose": selection.scope.purpose,
            "cursor": cursor,
            "limit": limit + 1,
            "summary": grant is not None,
        },
    )
    history.row_factory = dict_row
    rows = history.fetchall()
    if after and not rows:
        raise GrantError("cursor_expired")
    page = {
        "cutoff": rows[0]["cutoff"]
        if rows
        else tx.execute("SELECT statement_timestamp()").fetchone()[0],
        "dataset": dataset,
        "content": content,
        "modelRevision": model,
        "scopeKey": scope or None,
        "visibility": "summary" if grant else "references",
        "submissions": sources[:limit],
        "sourcesTruncated": len(sources) > limit,
        "items": [quality_item(row) for row in rows[:limit]],
        "truncated": len(rows) > limit,
        "nextAfter": None,
    }
    fit(page)
    resume = str(page["items"][-1]["judgment"]) if page["truncated"] else None
    token = audit(
        tx,
        ctx,
        Use("trace", Target(kind="domain")),
        "allowed",
        decision.grant_id,
        selection=start,
        granularity="quality",
        resume=resume,
    )
    if resume:
        page["nextAfter"] = token
    return page


def trace(
    db: Database,
    ctx: RequestContext,
    selection: Selection | QualityStart,
    granularity,
    limit,
    after,
    fit,
    *,
    direction=None,
    valid_at=None,
    known_at=None,
    grant=None,
    identity=None,
):
    with authorized_transaction(db, ctx) as tx:
        use = Use("trace", Target(kind="domain"))
        decision = decide_use(tx, ctx, use)
        if granularity == "quality":
            return _quality_history(tx, ctx, decision, selection, limit, after, fit)
        if selection.target.kind in lineage_processing.DECISIONS:
            lineage_processing.check_decision(tx, ctx, selection.target)
        elif selection.target.kind not in (
            "delivery",
            "mapping",
            "release",
            "supply_selection",
        ):
            _, gaps = _locate(tx, ctx, selection)
            if gaps:
                raise GrantError("invalid_field_scope")
        if granularity == "production":
            start = selection.model_dump(mode="json") | {"direction": direction}
            if selection.target.kind == "mapping":
                _mapping(tx, ctx, selection.target.ref)
                start.update(
                    grant=str(grant) if grant else None,
                    identity=str(identity) if identity else None,
                )
            cursor = (
                resume_trace(
                    tx, ctx, decision.grant_id, after, start, granularity, None
                )
                if after
                else None
            )
            result = lineage_processing.productions(
                tx,
                ctx,
                selection,
                direction,
                limit,
                cursor,
                grant=grant,
                identity=identity,
            )
            fit(result)
            resume = (
                str(result["items"][-1]["productionRef"])
                if result["truncated"]
                else None
            )
            token = audit(
                tx,
                ctx,
                use,
                "allowed",
                decision.grant_id,
                selection=start,
                granularity=granularity,
                resume=resume,
            )
            result["nextAfter"] = token if resume else None
            return result
        return _page(
            tx,
            ctx,
            decision,
            selection,
            granularity,
            limit,
            after,
            fit,
            valid_at=valid_at,
            known_at=known_at,
            grant=grant,
            identity=identity,
        )


def withdraw(db: Database, ctx: RequestContext, instruction: Instruction, confirm):
    start = instruction.target
    with authorized_transaction(db, ctx) as tx:
        use = Use("withdraw", Target(kind="domain"))
        decision = decide_use(tx, ctx, use)
        if instruction.issued_at > tx.execute("SELECT clock_timestamp()").fetchone()[0]:
            raise GrantError("future_instruction")
        mapping = start.kind == "mapping"
        if mapping:
            _mapping(tx, ctx, start.ref, stop=True)
            scope, gaps = instruction.scope, []
        else:
            scope, gaps = _locate(tx, ctx, instruction, stop=True)
        ref = record_restriction(
            tx,
            ctx,
            start.ref if start.kind == "submission" else None,
            source=start.ref if start.kind == "source" else None,
            dataset=start.ref if start.kind == "dataset" else None,
            content=start.ref if start.kind == "content" else None,
            result=start.ref if start.kind == "result" else None,
            calculation=start.ref if start.kind == "calculation" else None,
            computation=start.ref if start.kind == "computation" else None,
            binding=start.binding,
            revision=start.ref if mapping else None,
            action={
                "mapping": "combine",
                "calculation": "call",
                "computation": "call",
            }.get(start.kind, "read"),
            path=scope.path,
            position=scope.position,
            subject=scope.subject,
            purpose=scope.purpose,
            basis=instruction.instruction_ref,
            instruction=instruction,
            grant_id=decision.grant_id,
        )
        effective, decision_ref = tx.execute(
            """SELECT r.valid_from,a.id FROM governance.restriction r
               JOIN governance.audit a ON a.restriction_id=r.id WHERE r.id=%s""",
            (ref,),
        ).fetchone()
        if start.kind not in ("result", "computation", "calculation"):
            releases.stop_restricted(tx, start, scope, decision_ref, effective)
        return confirm(
            {
                "withdrawalRef": ref,
                "decisionRef": decision_ref,
                "target": start,
                "blockedScope": scope,
                "effectiveAt": effective,
                "unresolved": gaps,
                "pending": ["inventory"],
            }
        )


def withdrawal_basis(tx, ctx, ref):
    row = tx.execute(
        """SELECT r.valid_from,r.subject,r.purpose,r.field_path,r.member_position,
                  a.details->'instruction',a.id
           FROM governance.restriction r JOIN governance.audit a ON a.restriction_id=r.id
           WHERE r.id=%s AND r.organization=%s AND r.domain_key=%s
             AND a.action='withdraw' AND a.result='allowed'""",
        (ref, ctx.identity.organization, ctx.domain),
    ).fetchone()
    if not row:
        raise GrantError("not_found")
    effective, subject, purpose, path, position, raw, decision_ref = row
    instruction = Instruction.model_validate(raw)
    scope = Scope(path=path, position=position, subject=subject, purpose=purpose)
    return effective, decision_ref, instruction, scope


def inventory(
    db: Database, ctx: RequestContext, ref: UUID, limit, after, fit, *, deliveries=False
):
    with authorized_transaction(db, ctx) as tx:
        use = Use("trace", Target(kind="domain"))
        decision = decide_use(tx, ctx, use)
        effective, decision_ref, instruction, scope = withdrawal_basis(tx, ctx, ref)
        return _page(
            tx,
            ctx,
            decision,
            Selection(target=instruction.target, scope=scope),
            "inventory",
            limit,
            after,
            fit,
            withdrawal=ref,
            deliveries=deliveries,
            decisionRef=decision_ref,
            effectiveAt=effective,
            instruction=instruction,
            blockedScope=scope,
            unresolved=[
                k
                for k in ("path", "position")
                if getattr(scope, k) != getattr(instruction.scope, k)
            ],
        )


# 按选择而非交接分页，尚未领取的清单也可查。实际交接仍按 supply_selection 走原血缘页。
_EXIT = """
WITH anchor AS (
    SELECT r.id FROM service.release r
    JOIN governance.audit a ON a.id=r.prepared_by
    WHERE a.identity_context->>'organization'=%(org)s AND a.domain_key=%(domain)s
      AND (r.id=%(release)s OR r.product_id=%(product)s OR
        EXISTS (SELECT FROM service.selection s WHERE s.release_id=r.id AND s.id=%(supply_selection)s))
    UNION
    SELECT z.release_id FROM service.supply_stop z JOIN governance.audit a ON a.id=z.decision_id
    WHERE a.restriction_id=%(withdrawal)s AND a.domain_key=%(domain)s AND a.identity_context->>'organization'=%(org)s
), linked AS (
    SELECT DISTINCT i.content_id FROM anchor JOIN service.release_item i ON i.release_id=anchor.id
    WHERE %(release)s::uuid IS NOT NULL OR %(supply_selection)s::uuid IS NOT NULL
), refs AS (
    SELECT coalesce(s.id,r.id) AS cursor,r.id AS release,s.id AS selection,r.target_kind AS "targetKind",
        r.target_id AS "targetRef",coalesce(r.asset_version,r.service_version) AS version,
        r.scope_key AS "scopeKey",r.recipient,r.purpose,a.domain_key AS domain,
        coalesce(v.responsible,b.responsible,a.domain_key) AS responsible,
        s.effective_at AS "effectiveAt",least(r.valid_until,n.effective_at,z.effective_at) AS "effectiveUntil",
        z.decision_id AS "stopDecision",z.effective_at AS "stoppedAt",z.allow_prepared AS "allowPrepared",
        log.restriction_id AS "withdrawalRef",coalesce(log.details->>'reason',log.details->'instruction'->>'instructionRef') AS reason,
        CASE WHEN z.decision_id IS NOT NULL THEN CASE WHEN s.id IS NULL THEN 'cancelled' ELSE 'stopped' END
             WHEN h.active THEN 'active' WHEN s.id IS NOT NULL THEN 'ended'
             WHEN r.valid_until<=statement_timestamp() THEN 'expired' ELSE 'candidate' END AS status
    FROM service.release r JOIN governance.audit a ON a.id=r.prepared_by
    LEFT JOIN service.product_version v ON (v.product_id,v.number)=(r.product_id,r.service_version)
    LEFT JOIN storage.asset_version b ON (b.asset_id,b.number)=(r.asset_id,r.asset_version)
    LEFT JOIN service.selection s ON s.release_id=r.id
    LEFT JOIN service.selection n ON n.previous_id=s.id
    LEFT JOIN service.supply_head h ON h.id=s.id
    LEFT JOIN service.supply_stop z ON z.release_id=r.id AND z.selection_id IS NOT DISTINCT FROM s.id
    LEFT JOIN governance.audit log ON log.id=z.decision_id
    WHERE (r.id IN (SELECT id FROM anchor)
        AND (%(withdrawal)s::uuid IS NULL OR log.restriction_id=%(withdrawal)s)
        AND (%(supply_selection)s::uuid IS NULL OR s.id=%(supply_selection)s))
        OR EXISTS (SELECT FROM service.release_item i JOIN linked l ON l.content_id=i.content_id WHERE i.release_id=r.id
            AND (h.active OR (s.id IS NULL AND z.decision_id IS NULL AND (r.valid_until IS NULL OR r.valid_until>statement_timestamp()))
                OR (s.id IS NOT NULL AND i.retain_until>statement_timestamp())))
), page AS (
    SELECT * FROM refs WHERE (%(after)s::uuid IS NULL OR cursor>%(after)s) ORDER BY cursor LIMIT %(limit)s
)
SELECT p.*,statement_timestamp() AS cutoff,(SELECT count(*) FROM refs) AS matched,
    ARRAY(SELECT DISTINCT d.domain_key FROM refs x JOIN service.release_item i ON i.release_id=x.release
           JOIN storage.dataset ds ON ds.id=i.dataset_id JOIN model.domain d ON d.id=ds.domain_id
           WHERE x.release IN (SELECT id FROM anchor) OR i.content_id IN (SELECT content_id FROM linked)
           UNION SELECT domain FROM refs) AS domains,
    stats.*,pins.items AS pins
FROM page p
CROSS JOIN LATERAL (
    SELECT count(t.confirmed_at) AS provided,
        count(*) FILTER (WHERE t.confirmed_at IS NULL AND NOT t.pending) AS "notSent",
        count(*) FILTER (WHERE t.pending) AS unconfirmed
    FROM service.handoff h JOIN service.transmission t ON t.id=h.id WHERE h.selection_id=p.selection
) stats
CROSS JOIN LATERAL (
    SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object('domain',md.domain_key,'port',i.port,
        'dataset',i.dataset_id,'content',i.content_id,'representation',i.representation_id,
        'retainUntil',i.retain_until,'adoption',current_use.id)) ORDER BY i.item) AS items
    FROM service.release_item i JOIN storage.dataset ds ON ds.id=i.dataset_id JOIN model.domain md ON md.id=ds.domain_id
    LEFT JOIN LATERAL (SELECT id,revision_id FROM storage.adoption
        WHERE dataset_id=i.dataset_id AND scope_key=i.partition_key ORDER BY number DESC LIMIT 1
    ) current_use ON current_use.revision_id=i.content_id
    WHERE i.release_id=p.release AND (i.release_id IN (SELECT id FROM anchor) OR i.content_id IN (SELECT content_id FROM linked))
) pins
ORDER BY p.cursor
"""


def exit_references(db, ctx, target, limit, after, fit):
    with authorized_transaction(db, ctx) as tx:
        use = Use("trace", Target(kind="domain"))
        decision = decide_use(tx, ctx, use)
        start = target.model_dump(mode="json")
        cursor = (
            resume_trace(tx, ctx, decision.grant_id, after, start, "exit", None)
            if after
            else None
        )
        result = tx.execute(
            _EXIT,
            {
                "org": ctx.identity.organization,
                "domain": ctx.domain,
                "release": None,
                "supply_selection": None,
                "withdrawal": None,
                "product": None,
                target.kind: target.ref,
                "after": cursor,
                "limit": limit + 1,
            },
        )
        result.row_factory = dict_row
        rows = result.fetchall()
        if not rows and after:
            raise GrantError("cursor_expired")
        domains = set(rows[0]["domains"]) if rows else set()
        for key in domains - {ctx.domain}:
            require(tx, replace(ctx, domain=key), use)
        page = {
            "matched": rows[0]["matched"] if rows else 0,
            "cutoff": rows[0]["cutoff"]
            if rows
            else tx.execute("SELECT statement_timestamp()").fetchone()[0],
            "items": rows[:limit],
            "truncated": len(rows) > limit,
            "nextAfter": None,
        }
        fit(page)
        resume = str(page["items"][-1]["cursor"]) if page["truncated"] else None
        token = audit(
            tx,
            ctx,
            use,
            "allowed",
            decision.grant_id,
            selection=start,
            granularity="exit",
            resume=resume,
        )
        if resume:
            page["nextAfter"] = token
        return page
