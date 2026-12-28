"""U01 反查已签修订的真实使用。沿固定外键联查，不访问成员、条件取值或结果正文。"""

from dataclasses import replace
from datetime import datetime
from typing import Literal
from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import PrivateAttr

from . import ingestion
from .governance.evolution import Consumer, ImpactPage, ImpactRequest, assess_use
from .governance.policy import Target, Use
from .governance.records import require
from .lineage_declarations import declarations
from .lineage_records import PRODUCTION_USES, RECORDED_INPUTS
from .model.descriptor import DataDescriptor, Spec

# 锚点由同域修订比较确定。先按对象分页，再展开本页使用的片段和原始操作。
_ORIGINS = """
WITH RECURSIVE contracts AS (
    SELECT revision_id AS id FROM model.binding
    WHERE role='model' AND ordinal=0 AND direction='input' AND (target_revision=%(ref)s OR revision_id=%(ref)s)
), bindings AS (
    SELECT b.source_id,b.revision,b.contract_revision FROM ingestion.binding b
    JOIN contracts c ON c.id=b.contract_revision
), receipts AS (
    SELECT s.id,b.contract_revision FROM ingestion.submission s
    JOIN bindings b ON (b.source_id,b.revision)=(s.source_id,s.binding_revision)
), contents AS (
    SELECT id FROM storage.revision WHERE model_revision=%(ref)s
    UNION
    SELECT p.revision_id FROM storage.source_part p JOIN receipts s ON s.id=p.submission_id
), active AS (
    SELECT a.dataset_id,a.scope_key,a.id,a.revision_id,r.model_revision FROM
        (SELECT DISTINCT ON (dataset_id,scope_key) dataset_id,scope_key,id,revision_id
         FROM storage.adoption ORDER BY dataset_id,scope_key,number DESC) a
    JOIN storage.revision r ON r.id=a.revision_id
)
"""
_DEPENDENCIES = (
    _ORIGINS
    + """
, ports AS (
    SELECT r.id,r.service_version,i.port,m.target_revision AS reader,
           c.body->'ports' AS ports, p.domain_id IS NULL OR p.domain_id=md.domain_id AS local
    FROM service.release r
    JOIN service.release_item i ON i.release_id=r.id
    LEFT JOIN service.product p ON p.id=r.product_id
    LEFT JOIN service.product_version v ON (v.product_id,v.number)=(p.id,r.service_version)
    LEFT JOIN service.product_port b ON (b.product_id,b.version,b.port)=(p.id,r.service_version,i.port)
    LEFT JOIN model.revision c ON c.id=v.contract_revision
    LEFT JOIN model.binding m ON m.revision_id=c.id AND m.direction='output'
        AND (m.role,m.ordinal)=(i.role_key,i.ordinal)
    JOIN model.revision anchor ON anchor.id=%(ref)s JOIN model.definition md ON md.id=anchor.definition_id
    WHERE i.model_revision=%(ref)s OR c.id=%(ref)s OR b.mapping_revision=%(ref)s OR m.target_revision=%(ref)s
), supplied AS (
    SELECT p.*,h.id AS selection,h.scope_key FROM ports p
    JOIN service.supply_head h ON h.release_id=p.id WHERE h.active
), public_inputs AS (
    -- 选择固定历史服务版。契约角色定位端口，调用角色只定位本次实际投影。
    SELECT i.delivery_id,i.role_key,i.ordinal,p.id AS release_id,p.reader,
           i.input_scope#>'{output,descriptor,ordered}' AS ordered
    FROM ports p JOIN service.selection s ON s.release_id=p.id
    JOIN service.handoff h ON h.selection_id=s.id
    JOIN service.delivery_input i ON i.delivery_id=h.id AND i.port=p.port
    WHERE p.local AND p.reader=%(ref)s AND p.reader<>i.model_revision
), inputs AS (
    SELECT i.delivery_id,i.role_key,i.ordinal,i.content_id,i.submission_id,i.input_scope,i.read_decision,
       coalesce((i.input_scope->>'readerRevision')::uuid,i.model_revision) AS model_revision,i.dependencies,
       i.model_revision AS content_model
    FROM service.delivery_input i
    WHERE (i.input_scope->>'readerRevision')::uuid=%(ref)s OR i.model_revision=%(ref)s
       OR i.submission_id IN (SELECT id FROM receipts)
       OR (i.content_id IN (SELECT id FROM contents) AND EXISTS (
          SELECT FROM governance.audit au
          CROSS JOIN LATERAL jsonb_array_elements(i.input_scope->'paths') part
          JOIN governance.grant_record pg ON pg.id=(au.details->'sources'->((part->>'index')::int)->>'grant')::uuid
          WHERE au.id=i.read_decision AND pg.submission_id IN (SELECT id FROM receipts)))
)
"""
    + RECORDED_INPUTS
    + """
, declarations AS (
    SELECT * FROM jsonb_to_recordset(%(declarations)s)
       AS uses(kind text,id uuid,domain text,facts jsonb,blocking boolean)
)
"""
    + PRODUCTION_USES
    + """
, indirect AS (
    SELECT ref AS delivery_id,root_role AS role_key,root_ordinal AS ordinal,part FROM roots WHERE is_delivery
    UNION
    SELECT i.ref,i.root_role,i.root_ordinal,h.part || jsonb_build_object('via',coalesce(i.result_id,i.content_id))
    FROM inherited h JOIN consumed i ON i.producer=h.ref WHERE i.is_delivery
), deliveries AS (
    SELECT delivery_id FROM inputs UNION SELECT delivery_id FROM public_inputs
    UNION SELECT delivery_id FROM indirect
), domains AS (
    SELECT DISTINCT p.domain FROM inherited h JOIN products p ON p.ref=h.ref
    UNION SELECT domain FROM declarations
    UNION SELECT a.domain_key FROM deliveries d JOIN service.handoff h ON h.id=d.delivery_id
        JOIN governance.audit a ON a.id=h.disclosure_id WHERE h.query_basis ? 'processing'
    UNION SELECT a.domain_key FROM deliveries d JOIN service.handoff h ON h.id=d.delivery_id
        JOIN service.delivery_input i USING(delivery_id)
        JOIN governance.audit a ON a.id=i.read_decision WHERE h.query_basis ? 'processing'
    UNION SELECT i.domain FROM consumed i WHERE
       (i.is_delivery AND EXISTS(SELECT FROM indirect d WHERE d.delivery_id=i.ref))
       OR (NOT i.is_delivery AND EXISTS(SELECT FROM inherited h WHERE h.ref=i.ref))
)
"""
)

_USAGE = (
    _DEPENDENCIES
    + """
, targets AS (
    SELECT 'contract' AS kind,id,NULL::bigint AS binding FROM contracts WHERE id<>%(ref)s
    UNION ALL SELECT 'binding',source_id,revision FROM bindings
    UNION ALL SELECT 'submission',id,NULL FROM receipts
    UNION ALL SELECT 'dataset',s.id,NULL FROM storage.dataset s
       WHERE EXISTS (SELECT FROM active WHERE dataset_id=s.id AND model_revision=%(ref)s)
       OR (s.model_revision=%(ref)s AND (SELECT count(*) FROM active WHERE dataset_id=s.id)<greatest(cardinality(s.partitions),1))
    UNION ALL SELECT 'content',id,NULL FROM contents
    UNION ALL SELECT DISTINCT 'release',id,NULL::bigint FROM supplied WHERE local
    UNION ALL SELECT 'delivery',delivery_id,NULL::bigint FROM deliveries
    UNION ALL SELECT DISTINCT 'production',ref,NULL::bigint FROM inherited
    UNION ALL SELECT kind,id,NULL::bigint FROM declarations
), page AS (
    SELECT *,concat(kind,':',id,':',binding) AS cursor FROM targets
    WHERE concat(kind,':',id,':',binding)>%(after)s
    ORDER BY cursor LIMIT %(limit)s
)
SELECT p.*,statement_timestamp() AS cutoff,ARRAY(SELECT domain FROM domains) AS domains,
   CASE p.kind
   WHEN 'contract' THEN jsonb_build_object('policy',contract.body->'changes')
   WHEN 'binding' THEN jsonb_build_object('via',b.contract_revision,'binding',b.revision,'policy',contract.body->'changes',
      'current',NOT EXISTS (SELECT FROM ingestion.binding newer WHERE newer.source_id=b.source_id AND newer.revision>b.revision))
   WHEN 'submission' THEN jsonb_build_object('via',s.source_id,'binding',s.binding_revision,
      'policy',contract.body->'changes','action',s.change->'action','paths',q.patch_paths,
      'invalid',q.conflicts<>'[]'::jsonb OR q.unknowns<>'[]'::jsonb)
   WHEN 'dataset' THEN (SELECT jsonb_build_object('requirement',r.id,
      'conditions',ARRAY(SELECT c-'value' FROM jsonb_array_elements(
          CASE jsonb_typeof(r.rules->'quality') WHEN 'array' THEN r.rules->'quality'
               ELSE jsonb_build_array(r.rules->'quality') END) AS rule,
          LATERAL (VALUES (rule->'eligibility'),(rule->'predicate')) v(c)
          WHERE jsonb_typeof(c)='object'))
      FROM storage.requirement r WHERE r.dataset_id=p.id ORDER BY number DESC LIMIT 1)
   WHEN 'content' THEN jsonb_build_object('via',r.dataset_id,'scope',r.scope_key,
      'selection',CASE WHEN a.revision_id=p.id THEN a.id END,'current',a.revision_id=p.id,
      'reader',r.model_revision,'writers',(
          SELECT jsonb_agg(DISTINCT m.target_revision)
          FROM storage.source_part sp JOIN ingestion.submission t ON t.id=sp.submission_id
          JOIN ingestion.binding ib ON (ib.source_id,ib.revision)=(t.source_id,t.binding_revision)
          JOIN model.binding m ON m.revision_id=ib.contract_revision AND m.role='model' AND m.ordinal=0 AND m.direction='input'
          WHERE sp.revision_id=r.id AND (r.model_revision=%(ref)s OR t.id IN (SELECT id FROM receipts))))
   WHEN 'release' THEN (SELECT jsonb_build_object('selection',s.selection,'scope',s.scope_key,'current',true,
        'fields',ARRAY(SELECT field FROM supplied item
          CROSS JOIN LATERAL jsonb_array_elements(item.ports) AS x(descriptor)
          CROSS JOIN LATERAL jsonb_array_elements(x.descriptor->'fields') field
          WHERE item.id=p.id AND x.descriptor->>'port'=item.port))
        FROM supplied s WHERE s.id=p.id LIMIT 1)
   WHEN 'calculation' THEN declaration.facts
   WHEN 'virtual' THEN declaration.facts
   WHEN 'production' THEN jsonb_build_object('outputs',jsonb_build_array(prod.output_key),
       'result',prod.result_id,'content',prod.content_id,
       'adoptedResult',prod.adopted_result,'selection',prod.selection,
       'parts',(SELECT jsonb_agg(part) FROM inherited WHERE ref=p.id))
   WHEN 'delivery' THEN jsonb_build_object('confirmed',d.confirmed_at IS NOT NULL,'pendingTransmission',d.pending,
      'plan',CASE WHEN h.query_basis ? 'processing' THEN jsonb_build_object('processing',h.query_basis->'processing')
                  ELSE h.query_basis END,'origins',h.output_basis->'origins','ordered',h.output_basis#>'{descriptor,ordered}',
      'outputs',ARRAY(SELECT DISTINCT o.output_key FROM service.output_input o WHERE o.delivery_id=h.id
           AND EXISTS (SELECT FROM (SELECT role_key,ordinal FROM inputs WHERE delivery_id=h.id
              UNION ALL SELECT role_key,ordinal FROM indirect WHERE delivery_id=h.id) z
              WHERE (z.role_key,z.ordinal)=(o.role_key,o.ordinal)) ORDER BY o.output_key),
      'parts',coalesce((
         SELECT jsonb_agg(DISTINCT jsonb_build_object('via',coalesce(i.content_id,i.submission_id),
            'reader',i.model_revision,'plan',i.input_scope->'query','origins',i.input_scope#>'{output,origins}',
            'ordered',i.input_scope#>'{output,descriptor,ordered}','dependencies',coalesce(part->'dependencies',i.dependencies),'internal',ARRAY(
              SELECT c-'value' FROM jsonb_array_elements((g.permissions->'internal') ||
                coalesce(pg.permissions->'internal','[]')) c)))
         FROM inputs i JOIN governance.audit au ON au.id=i.read_decision
         JOIN governance.grant_record g ON g.id=au.grant_id
         LEFT JOIN LATERAL jsonb_array_elements(i.input_scope->'paths') part ON true
         LEFT JOIN LATERAL (SELECT au.details->'sources'->((part->>'index')::int) AS src) part_info ON true
         LEFT JOIN governance.grant_record pg ON pg.id=(src->>'grant')::uuid
         WHERE i.delivery_id=h.id AND (i.submission_id IS NOT NULL OR i.model_revision=%(ref)s OR i.content_model=%(ref)s
           OR pg.submission_id IN (SELECT id FROM receipts))), '[]'::jsonb)
      || coalesce((SELECT jsonb_agg(jsonb_build_object(
            'via',u.release_id,'reader',u.reader,'ordered',u.ordered,
            'projection',ARRAY(SELECT o->'path' FROM jsonb_array_elements(h.query_basis->'projection') o
                WHERE (o->>'role',(o->>'ordinal')::bigint)=(u.role_key,u.ordinal))))
          FROM public_inputs u WHERE u.delivery_id=h.id),'[]'::jsonb)
      || coalesce((SELECT jsonb_agg(DISTINCT part) FROM indirect WHERE delivery_id=h.id),'[]'::jsonb))
   END AS facts
FROM page p
LEFT JOIN bindings b ON p.kind='binding' AND b.source_id=p.id AND b.revision=p.binding
LEFT JOIN ingestion.submission s ON p.kind='submission' AND s.id=p.id
LEFT JOIN receipts rec ON rec.id=s.id
LEFT JOIN ingestion.reconciliation q ON q.submission_id=s.id
LEFT JOIN model.revision contract ON contract.id=CASE WHEN p.kind='contract' THEN p.id ELSE coalesce(b.contract_revision,rec.contract_revision) END
LEFT JOIN storage.revision r ON p.kind='content' AND r.id=p.id
LEFT JOIN LATERAL (SELECT id,revision_id FROM storage.adoption
    WHERE dataset_id=r.dataset_id AND scope_key=r.scope_key ORDER BY number DESC LIMIT 1) a ON true
LEFT JOIN service.handoff h ON p.kind='delivery' AND h.id=p.id
LEFT JOIN service.transmission d ON d.id=h.id
LEFT JOIN declarations declaration ON declaration.kind=p.kind AND declaration.id=p.id
LEFT JOIN products prod ON p.kind='production' AND prod.ref=p.id
ORDER BY p.cursor
"""
)


def _parameters(tx, revision):
    organization = tx.execute(
        """SELECT d.organization FROM model.revision r
        JOIN model.definition f ON f.id=r.definition_id
        JOIN model.domain d ON d.id=f.domain_id WHERE r.id=%s""",
        (revision,),
    ).fetchone()[0]
    references = declarations(tx, organization, revision, _ORIGINS)
    return {
        "ref": revision,
        "org": organization,
        "include_results": True,
        "declarations": Jsonb(references),
    }


def _trace_domains(tx, ctx, domains):
    for domain in sorted(set(domains) - {ctx.domain}):
        require(tx, replace(ctx, domain=domain), Use("trace", Target(kind="domain")))


def usage_page(
    tx, ctx, baseline, writer, reader, request: ImpactRequest, declared, budget
):
    query = tx.execute(
        _USAGE,
        _parameters(tx, baseline)
        | {"after": request.after or "", "limit": request.limit + 1},
    )
    query.row_factory = dict_row
    rows = query.fetchall()
    if rows:
        _trace_domains(tx, ctx, rows[0]["domains"])
    used = [
        Consumer(row["kind"], row["id"], row["facts"]) for row in rows[: request.limit]
    ]
    changed = {
        use.ref for use in used if use.kind == "submission" and use.facts["action"]
    }
    if changed:
        submissions = ingestion.get_submissions(tx, writer.domain, changed)
        disputes = ingestion.disputed(tx, changed)
        for use in used:
            if use.kind == "submission" and use.ref in changed:
                use.facts["pending"] = ingestion.outstanding(
                    submissions[use.ref], disputes
                )
    # 内容版的目标解释与实际写方可以是同一定义的不同修订。按页一次取得。
    models = {str(m.revision): m.descriptor for m in (writer, reader)}
    refs = {
        ref for use in used for ref in use.counterparts(request.baseline)
    } - models.keys()
    if refs:
        for ref, body in tx.execute(
            "SELECT id,body->'descriptor' FROM model.revision WHERE id=ANY(%s::uuid[])",
            (list(refs),),
        ):
            models[str(ref)] = DataDescriptor.model_validate(body)
    result = ImpactPage(
        baseline=baseline,
        direction=request.baseline,
        declared=declared,
        cutoff=rows[0]["cutoff"]
        if rows
        else tx.execute("SELECT statement_timestamp()").fetchone()[0],
        items=[
            assess_use(use, writer, reader, request.baseline, models) for use in used
        ],
    )
    return result.fit(rows, budget)


class Transition(Spec):
    action: Literal[
        "rebind",
        "migrate",
        "unselected",
        "revise_product",
        "switch_release",
        "stop_calculation",
        "replace_virtual",
    ]
    ref: UUID
    binding: int | None = None
    service_version: int | None = None
    scope_key: str | None = None
    selection: UUID | None = None
    content: UUID | None = None


class RetirementImpact(Spec):
    _domains: tuple[str, ...] = PrivateAttr()
    cutoff: datetime
    bindings: int
    selections: int
    products: int
    releases: int
    unselected: int
    retained_origins: int
    calculations: int
    virtual_selections: int
    productions: int
    retained_adoptions: int
    confirmed: int
    unconfirmed: int
    last_delivery: datetime | None
    external: Literal["unknown"] = "unknown"
    items: list[Transition]
    truncated: bool

    def check_scope(self, tx, ctx):
        _trace_domains(tx, ctx, self._domains)


def retirement_impact(tx, revision):
    """按当前绑定和每个分区末次选择核缺口。来源留痕与实际服务分别计数。"""
    row = tx.execute(
        _DEPENDENCIES
        + """
    , remaining(action,ref,binding,scope,selection,content) AS (
       SELECT 'rebind',b.source_id,b.revision,NULL::text,NULL::uuid,NULL::uuid FROM bindings b
       WHERE NOT EXISTS (SELECT FROM ingestion.binding newer
             WHERE newer.source_id=b.source_id AND newer.revision>b.revision)
       UNION ALL
       SELECT 'migrate',dataset_id,NULL,scope_key,id,revision_id FROM active WHERE model_revision=%(ref)s
       UNION ALL
       SELECT 'revise_product',v.product_id,v.number,NULL,NULL,NULL
       FROM service.product_version v JOIN service.product p ON p.id=v.product_id
       WHERE p.exited_by IS NULL AND NOT EXISTS (SELECT FROM service.product_version n
            WHERE n.product_id=v.product_id AND n.number>v.number)
         AND (v.contract_revision=%(ref)s OR EXISTS (SELECT FROM model.binding b
            WHERE b.revision_id=v.contract_revision AND b.direction='output' AND b.target_revision=%(ref)s)
           OR EXISTS (SELECT FROM service.product_port port WHERE port.product_id=v.product_id
            AND port.version=v.number AND port.mapping_revision=%(ref)s))
       UNION ALL
       SELECT DISTINCT 'switch_release',CASE WHEN local THEN id END,service_version,
              CASE WHEN local THEN scope_key END,selection,NULL::uuid FROM supplied
       UNION ALL
       SELECT 'unselected',s.id,NULL,k,NULL,NULL FROM storage.dataset s
       CROSS JOIN LATERAL unnest(CASE WHEN cardinality(s.partitions)=0 THEN ARRAY[''] ELSE s.partitions END) k
       WHERE s.model_revision=%(ref)s AND NOT EXISTS
           (SELECT FROM active a WHERE a.dataset_id=s.id AND a.scope_key=k)
       UNION ALL
       SELECT 'stop_calculation',id,NULL,NULL,NULL,NULL FROM declarations
       WHERE kind='calculation' AND blocking
       UNION ALL
       SELECT 'replace_virtual',(facts->>'dataset')::uuid,NULL,facts->>'scope',id,(facts->>'content')::uuid
       FROM declarations WHERE kind='virtual' AND blocking
    ), history AS (
       SELECT i.delivery_id,d.confirmed_at,d.pending FROM deliveries i
       JOIN service.transmission d ON d.id=i.delivery_id
    )
    SELECT statement_timestamp(),
       count(*) FILTER (WHERE action='rebind'),count(*) FILTER (WHERE action='migrate'),
       count(*) FILTER (WHERE action='unselected'),
       (SELECT count(*) FROM active WHERE model_revision<>%(ref)s AND revision_id IN (SELECT id FROM contents)),
       (SELECT count(confirmed_at) FROM history),(SELECT count(*) FROM history WHERE pending),
       (SELECT max(confirmed_at) FROM history),
       ARRAY(SELECT jsonb_build_object('action',action,'ref',ref,'binding',CASE WHEN action='rebind' THEN binding END,
              'serviceVersion',CASE WHEN action IN ('revise_product','switch_release') THEN binding END,
              'scopeKey',nullif(scope,''),'selection',selection,'content',content)
             FROM remaining WHERE ref IS NOT NULL ORDER BY action,ref,scope LIMIT 8),count(*) FILTER (WHERE action='revise_product'),
       count(*) FILTER (WHERE action='switch_release'),
       count(*) FILTER (WHERE action='stop_calculation'),
       count(*) FILTER (WHERE action='replace_virtual'),
       (SELECT count(*) FROM products p WHERE p.adopted_result IS NULL AND p.ref IN (SELECT ref FROM inherited)),
       (SELECT count(*) FROM products p WHERE p.adopted_result IS NOT NULL AND p.ref IN (SELECT ref FROM inherited)),
       ARRAY(SELECT domain FROM domains)
    FROM remaining
    """,
        _parameters(tx, revision),
    ).fetchone()
    impact = RetirementImpact(
        cutoff=row[0],
        bindings=row[1],
        selections=row[2],
        unselected=row[3],
        retained_origins=row[4],
        confirmed=row[5],
        unconfirmed=row[6],
        last_delivery=row[7],
        items=row[8],
        products=row[9],
        releases=row[10],
        calculations=row[11],
        virtual_selections=row[12],
        productions=row[13],
        retained_adoptions=row[14],
        truncated=sum(row[1:4]) + sum(row[9:13]) > len(row[8]),
    )
    impact._domains = tuple(row[15])
    return impact
