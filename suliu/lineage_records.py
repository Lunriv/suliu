"""U01、U07 与 U09 沿同一份实际生产、虚拟求值证据反查。禁止重新解析今天的选择。"""

RECORDED_INPUTS = """
, products AS (
    SELECT p.ref,p.decision_id,p.result_id,p.content_id,p.output_key,p.calculation_id,
        p.evidence->'revisions' AS revisions,(p.evidence->>'adoptedResult')::uuid AS adopted_result,
        chosen.id AS selection,
        a.domain_key AS domain,a.identity_context->>'subject' AS subject,
        a.purpose,a.happened_at
    FROM computation.production p JOIN governance.audit a ON a.id=p.decision_id
    LEFT JOIN storage.adoption chosen ON chosen.decision_id=p.decision_id AND chosen.revision_id=p.content_id
    WHERE a.identity_context->>'organization'=%(org)s
), recordings AS (
    SELECT false AS is_delivery,i.production_id AS ref,i.role_key,i.ordinal,i.submission_id,
        i.content_id,i.result_id,i.read_decision,i.input_scope,i.dependencies,NULL::uuid AS reader
    FROM computation.production_input i JOIN products own ON own.ref=i.production_id
    UNION ALL
    SELECT true,i.delivery_id,i.role_key,i.ordinal,i.submission_id,i.content_id,i.result_id,
        i.read_decision,i.input_scope,i.dependencies,
        coalesce((i.input_scope->>'readerRevision')::uuid,i.model_revision)
    FROM service.delivery_input i JOIN governance.audit a ON a.id=i.read_decision
    WHERE (i.input_scope ? 'evaluation' OR %(include_results)s AND
        (i.result_id IS NOT NULL OR EXISTS(SELECT FROM products p WHERE p.content_id=i.content_id)))
      AND a.identity_context->>'organization'=%(org)s
), expanded AS (
    -- 根角色和序号标识一次交接或生产内的实际输入段。路径只在这一次求值内解释。
    SELECT i.is_delivery,i.ref,i.role_key AS root_role,i.ordinal AS root_ordinal,
        ARRAY[]::bigint[] AS trail,i.role_key,i.ordinal,i.submission_id,
        i.content_id,i.result_id,i.read_decision,i.input_scope,i.dependencies,i.reader
    FROM recordings i
    UNION ALL
    SELECT i.is_delivery,i.ref,i.root_role,i.root_ordinal,array_append(i.trail,n),
        step->>'role_key',(step->>'ordinal')::bigint,(step->>'submission_id')::uuid,
        (step->>'content_id')::uuid,(step->>'result_id')::uuid,(step->>'read_decision')::uuid,
        step->'input_scope',step->'dependencies',(step->>'reader')::uuid
    FROM expanded i CROSS JOIN LATERAL
      jsonb_array_elements(i.input_scope#>'{evaluation,inputs}') WITH ORDINALITY children(step,n)
), consumed AS (
    SELECT i.*,a.domain_key AS domain,a.purpose,a.grant_id,a.identity_context->>'subject' AS subject,
        a.details->>'processor' AS processor,a.details->'sources' AS sources,
        a.details->'membership' AS membership,
        jsonb_build_array(i.is_delivery,i.ref,i.root_role,i.root_ordinal,i.trail) AS node,
        r.dataset_id,r.model_revision AS content_model,upstream.ref AS producer
    FROM expanded i
    JOIN governance.audit a ON a.id=i.read_decision
    LEFT JOIN storage.revision r ON r.id=i.content_id
    LEFT JOIN products upstream
        ON upstream.result_id=i.result_id OR upstream.content_id=i.content_id
    WHERE a.identity_context->>'organization'=%(org)s
)
"""


# 基于同一份已记录依赖定位原生产，供历史使用与尚未执行的虚拟选择共用。
PRODUCTION_USES = """
, roots AS (
    -- 物化生产和实际展开的虚拟读取按真正选择的读方版判断。原生产只沿结果或内容编号传播。
    SELECT i.is_delivery,i.ref,i.root_role,i.root_ordinal,jsonb_build_object(
        'via',coalesce(i.content_id,i.submission_id),'processing',true,
        'reader',coalesce(i.reader,used.reader,i.content_model),
        'dependencies',ARRAY(SELECT leaf FROM jsonb_array_elements(i.dependencies) leaf
          WHERE path IS NULL OR EXISTS(SELECT FROM jsonb_array_elements(path->'dependencies') real WHERE real=leaf)),
        'internal',ARRAY(SELECT c-'value' FROM jsonb_array_elements(
          coalesce(g.permissions->'internal','[]') || coalesce(pg.permissions->'internal','[]')) c)
    ) AS part
    FROM consumed i JOIN governance.grant_record g ON g.id=i.grant_id
    LEFT JOIN LATERAL jsonb_array_elements(i.input_scope->'paths') path ON true
    LEFT JOIN governance.grant_record pg ON pg.id=(i.sources->((path->>'index')::int)->>'grant')::uuid
    LEFT JOIN LATERAL (
        SELECT (b->>'revision')::uuid AS reader FROM computation.production p,
            jsonb_array_elements(p.binding->'inputs') b
        WHERE NOT i.is_delivery AND cardinality(i.trail)=0 AND p.ref=i.ref
          AND b#>>'{source,role}'=i.role_key AND (b#>>'{source,ordinal}')::bigint
              =coalesce((i.input_scope->>'ordinal')::bigint,i.ordinal)
    ) used ON true
    WHERE (NOT i.is_delivery OR cardinality(i.trail)>0) AND i.result_id IS NULL AND (
        i.reader=%(ref)s OR used.reader=%(ref)s OR i.content_model=%(ref)s
        OR i.submission_id IN (SELECT id FROM receipts) OR pg.submission_id IN (SELECT id FROM receipts))
    UNION ALL
    SELECT false,pc.production_id,NULL,NULL,
        jsonb_build_object('via',u.mapping_revision,'processing',true,'dependencies','[]'::jsonb)
    FROM computation.production_combination pc JOIN governance.combination_use u USING (decision_id)
    WHERE u.mapping_revision=%(ref)s
    UNION ALL
    SELECT true,oc.delivery_id,NULL,NULL,
        jsonb_build_object('via',u.mapping_revision,'processing',true,'dependencies','[]'::jsonb)
    FROM service.output_combination oc JOIN governance.combination_use u USING (decision_id)
    WHERE u.mapping_revision=%(ref)s
    UNION ALL
    SELECT i.is_delivery,i.ref,i.root_role,i.root_ordinal,
        jsonb_build_object('via',i.content_id,'processing',true,'dependencies','[]'::jsonb)
    FROM consumed i WHERE EXISTS (
        SELECT FROM jsonb_array_elements(i.input_scope#>'{evaluation,binding,combinations}') term
        WHERE term#>>'{combination,mapping}'=%(ref)s::text)
), inherited AS (
    SELECT ref,part FROM roots WHERE NOT is_delivery
    UNION
    SELECT i.ref,h.part || jsonb_build_object('via',coalesce(i.result_id,i.content_id))
    FROM inherited h JOIN consumed i ON i.producer=h.ref WHERE NOT i.is_delivery
)
"""
