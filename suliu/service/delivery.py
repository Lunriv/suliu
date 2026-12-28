"""受限同步响应的交接依据。可从输入反查，不留结果副本。"""

from uuid import UUID

from psycopg.types.json import Jsonb

from ..computation.plan import Result, ResultBasis
from ..database import Session
from ..model.descriptor import DataDescriptor


def _basis(result: ResultBasis, descriptor: DataDescriptor):
    bound = result.bound
    read = result.read
    fixed = read.slice
    # 参数由读取决定中的授权版和谓词位置还原，内部条件沿用同版授权。
    query = (
        bound.plan.model_dump(mode="json", exclude={"predicate": {"value"}})
        if bound.plan
        else None
    )
    output = {
        "descriptor": descriptor.model_dump(mode="json", by_alias=True),
        "positions": read.positions,
        "truncated": read.truncated,
        "origins": bound.origins,
    }
    if read.duplicates:
        output["duplicates"] = {str(k): v for k, v in read.duplicates.items()}
    if bound.source.submission is not None:
        contents = [None]
        contract = fixed.model.contract_revision
        scopes = [
            {
                "positions": fixed.positions,
                "coverage": fixed.coverage,
                "excluded": fixed.excluded,
                "missing": fixed.missing,
                "excess": fixed.excess,
            }
        ]
    else:
        contents = [g.content for g in fixed.selections]
        contract = None
        scopes = [
            {
                "offset": g.start,
                "paths": [],
                "coverage": fixed.coverage,
                "selection": str(g.adoption) if g.adoption else None,
                "scopeKey": g.scope or None,
                **(
                    {"timeBasis": g.basis.model_dump(mode="json", by_alias=True)}
                    if g.basis
                    else {}
                ),
            }
            for g in fixed.selections
        ]
        index = 0
        for logical, part, dependencies in result.source_dependencies():
            group = fixed.selections[part.group]
            scope = scopes[part.group]
            local = [group.local(pos) for pos in logical]
            computed = part.submission is None
            if computed and part.evaluation is not None:
                scope["evaluation"] = part.evaluation
            scope["paths"].append(
                {
                    "index": None if computed else index,
                    **({"computed": True} if computed else {}),
                    "logical": local,
                    **(
                        {"slicePositions": list(logical)}
                        if group.locals is not None
                        else {}
                    ),
                    "positions": part.positions,
                    "dependencies": sorted(dependencies),
                }
            )
            if not computed:
                index += 1

    def key(value):
        return str(value) if value else None

    inputs = [
        {
            "role_key": bound.source.role,
            "ordinal": bound.source.ordinal + i,
            "submission_id": key(bound.source.submission),
            "contract_revision": key(contract),
            "content_id": key(content),
            "reader": str(fixed.model.revision),
            "read_decision": str(read.decision_ref),
            "input_scope": scope
            | {"physical": {str(k): v for k, v in read.locations[i].items()}},
            "dependencies": sorted(bound.dependencies),
        }
        for i, (content, scope) in enumerate(zip(contents, scopes, strict=True))
    ]
    return query, output, inputs


def _store(
    tx,
    ref,
    approval,
    recipient,
    purpose,
    query,
    output,
    inputs,
    selection=None,
    file=None,
    calculation=None,
):
    if file:
        file.bind(approval, selection, inputs)
    if file and file.original:
        ports = [
            (item["role_key"], item["ordinal"], item["disclosure_id"])
            for item in inputs[1:]
            if item.get("port")
        ]
        tx.execute(
            """WITH attempt AS (
                INSERT INTO service.file_attempt(delivery_id,disclosure_id,volume,body_digest)
                VALUES (%s,%s,%s,%s) RETURNING disclosure_id)
            INSERT INTO service.attempt_port(attempt_id,role_key,ordinal,disclosure_id)
            SELECT a.disclosure_id, p->>0, (p->>1)::bigint, (p->>2)::uuid
            FROM attempt a CROSS JOIN jsonb_array_elements(%s) p""",
            (ref, approval, file.number, file.digest, Jsonb(ports)),
        )
        return
    tx.execute(
        """
        WITH handoff AS (INSERT INTO service.handoff
            (id,disclosure_id,recipient,purpose,query_basis,output_basis,selection_id,file_manifest,calculation_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id,disclosure_id,file_manifest),
        first_volume AS (
            INSERT INTO service.file_attempt(delivery_id,disclosure_id,volume,body_digest)
            SELECT id,disclosure_id,0,%s FROM handoff WHERE file_manifest IS NOT NULL
        )
        INSERT INTO service.delivery_input
          (delivery_id,role_key,ordinal,submission_id,contract_revision,content_id,
           model_revision,read_decision,input_scope,dependencies,port,disclosure_id,mapping_revision,mapping_grant,result_id)
        SELECT h.id,i.role_key,i.ordinal,i.submission_id,i.contract_revision,i.content_id,
          coalesce(r.model_revision,i.reader),i.read_decision,
          CASE WHEN r.model_revision<>i.reader THEN i.input_scope || jsonb_build_object('readerRevision',i.reader)
               ELSE i.input_scope END,i.dependencies,i.port,i.disclosure_id,i.mapping_revision,i.mapping_grant,i.result_id
        FROM handoff h CROSS JOIN jsonb_to_recordset(%s) AS i(role_key text,ordinal bigint,submission_id uuid,
           contract_revision uuid,content_id uuid,reader uuid,read_decision uuid,input_scope jsonb,dependencies jsonb,
           port text,disclosure_id uuid,mapping_revision uuid,mapping_grant uuid,result_id uuid)
        LEFT JOIN storage.revision r ON r.id=i.content_id
        """,
        (
            ref,
            approval,
            recipient,
            purpose,
            Jsonb(query),
            Jsonb(output),
            selection,
            Jsonb(file.manifest) if file else None,
            calculation,
            file.digest if file else None,
            Jsonb(inputs),
        ),
    )


def virtual_inputs(segments):
    """仅恢复虚拟端使用的实际绑定；历史授权不能作为本次许可。"""
    result = {}
    for p in segments:
        if prior := p["input_scope"].get("evaluation"):
            result[str(p["content_id"])] = {
                "binding": prior["binding"],
                "inputs": virtual_inputs(prior["inputs"]),
            }
    return result


def processed_input(result: ResultBasis) -> list[dict]:
    return _basis(result, result.descriptor)[2]


def mark_read_positions(parts, positions):
    """保留整次读取的逻辑坐标，每个内容段只登记属于该段的入选位置。"""
    if len(parts) == 1:
        parts[0]["input_scope"]["readPositions"] = positions
        return
    destination = {}
    for part in parts:
        scope = part["input_scope"]
        selected = scope["readPositions"] = []
        order = scope["readOrdinals"] = []
        for path in scope["paths"]:
            indexes = path.get("slicePositions")
            if indexes is None:
                indexes = (scope["offset"] + local for local in path["logical"])
            for pos in indexes:
                destination[pos] = selected, order
    for index, pos in enumerate(positions):
        selected, order = destination[pos]
        selected.append(pos)
        order.append(index)


def admit_alternatives(tx, identity, alternatives):
    """同接收方、同互斥组的并行交接须看到前次已提交的保留。"""
    if not alternatives:
        return True
    keys = sorted(alternatives)
    recipient = identity.response_recipient
    tx.execute(
        """SELECT pg_advisory_xact_lock(hashtextextended(
            jsonb_build_array(%s::text,%s::text,k)::text,0))
           FROM unnest(%s::text[]) AS k ORDER BY k""",
        (identity.organization, recipient, keys),
    )
    return not tx.execute(
        """SELECT 1 FROM service.disclosure_scope s JOIN service.handoff h ON h.id=s.delivery_id
           WHERE s.organization=%s AND s.recipient=%s AND s.scope_key=ANY(%s::text[])
             AND s.alternative<>(%s::jsonb->>s.scope_key)
             AND (h.interruption IS NULL OR h.interruption NOT IN ('not_started','headers_only'))
           LIMIT 1""",
        (identity.organization, recipient, keys, Jsonb(alternatives)),
    ).fetchone()


def reserve_alternatives(tx, ref, identity, alternatives):
    if alternatives:
        tx.execute(
            """INSERT INTO service.disclosure_scope(delivery_id,organization,recipient,scope_key,alternative)
               SELECT %s,%s,%s,key,value FROM jsonb_each_text(%s)""",
            (
                ref,
                identity.organization,
                identity.response_recipient,
                Jsonb(alternatives),
            ),
        )


def prepare_outputs(
    tx,
    ref,
    approval,
    recipient,
    purpose,
    query,
    output,
    inputs,
    ports,
    *,
    calculation=None,
    file=None,
):
    """实读段只记一次；交接中每个已提供的端独立回指所需段和披露。"""
    _store(
        tx,
        ref,
        approval,
        recipient,
        purpose,
        query,
        output,
        inputs,
        file=file,
        calculation=calculation,
    )
    if file and file.original:
        return
    tx.execute(
        """WITH ports AS (
            SELECT * FROM jsonb_to_recordset(%s) AS e(
                key text, decision uuid, supplied jsonb, sources jsonb, combinations uuid[])
        ), added AS (
            INSERT INTO service.output_scope(delivery_id,output_key,disclosure_id,supplied)
            SELECT %s,key,decision,supplied FROM ports RETURNING delivery_id,output_key
        ), combinations AS (
            INSERT INTO service.output_combination(delivery_id,output_key,decision_id)
            SELECT a.delivery_id,a.output_key,unnest(p.combinations)
            FROM added a JOIN ports p ON p.key=a.output_key
        )
        INSERT INTO service.output_input(delivery_id,output_key,role_key,ordinal,disclosure_id,dependencies)
        SELECT a.delivery_id,a.output_key,s.role_key,s.ordinal,s.disclosure_id,s.dependencies
        FROM added a JOIN ports p ON p.key=a.output_key
        CROSS JOIN LATERAL jsonb_to_recordset(p.sources)
          AS s(role_key text,ordinal bigint,disclosure_id uuid,dependencies jsonb)
        """,
        (Jsonb(ports), ref),
    )


def prepare(
    tx: Session,
    ref: UUID,
    result: Result,
    recipient: str,
    purpose: str,
    approval: UUID,
    descriptor: DataDescriptor,
    file=None,
):
    _store(
        tx, ref, approval, recipient, purpose, *_basis(result, descriptor), file=file
    )


def prepare_supply(
    tx, ref, prepared, approvals, recipient, purpose, selection, projection, file=None
):
    inputs = []
    counts = []
    for (slot, result, _, descriptor, mapping), approval in zip(
        prepared, approvals, strict=True
    ):
        plan, out, (entry,) = _basis(result, descriptor)
        entry.update(
            port=slot.port,
            disclosure_id=str(approval.ref),
            mapping_revision=str(mapping[0]) if mapping else None,
            mapping_grant=str(mapping[1]) if mapping else None,
        )
        entry["input_scope"].update(
            query=plan, output=out, carriers=list(entry["input_scope"]["physical"])
        )
        inputs.append(entry)
        counts.append(
            {
                "role": slot.role,
                "ordinal": slot.ordinal,
                "port": slot.port,
                "members": len(result.read.positions),
                "coverage": descriptor.coverage,
            }
        )
    query = {"projection": [o.model_dump(mode="json") for o in projection]}
    coverage = next(
        (v for v in ("partial", "unknown") if any(c["coverage"] == v for c in counts)),
        "complete",
    )
    _store(
        tx,
        ref,
        approvals[0].ref,
        recipient,
        purpose,
        query,
        {
            "ports": counts,
            "members": sum(c["members"] for c in counts),
            "coverage": coverage,
        },
        inputs,
        selection,
        file,
    )


def release_body(tx: Session, ref: UUID):
    tx.execute(
        "UPDATE service.handoff SET sending_at=clock_timestamp() WHERE id=%s AND sending_at IS NULL",
        (ref,),
    )


def observe(tx: Session, ref: UUID, interruption: str | None, sent: int):
    if interruption is None:
        tx.execute(
            "INSERT INTO service.delivery (id,body_bytes) VALUES (%s,%s)", (ref, sent)
        )
    else:
        tx.execute(
            """UPDATE service.handoff SET interruption=%s,observed_bytes=%s
                      WHERE id=%s""",
            (interruption, sent, ref),
        )


def bind_destination(tx, ref, observation, version, fields, decision):
    return (
        tx.execute(
            """INSERT INTO service.delivery_destination
           (delivery_id, observation_id, dataset_version, field_mappings, decision_id)
           VALUES (%s,%s,%s,%s,%s) ON CONFLICT (delivery_id) DO NOTHING
           RETURNING delivery_id""",
            (ref, observation, version, Jsonb(fields), decision),
        ).fetchone()
        is not None
    )


def lookup(tx: Session, ref: UUID):
    # 查证不读源成员，也不向查证方返回输入路径、筛选参数或具体行号。
    return tx.execute(
        """
        SELECT i.submission_id,coalesce((i.input_scope->>'readerRevision')::uuid,i.model_revision),h.recipient,h.purpose,
               h.interruption,d.confirmed_at,d.body_bytes,h.observed_bytes,
               coalesce(jsonb_array_length(h.output_basis->'positions'),(h.output_basis->>'members')::int),
               coalesce(h.output_basis->'descriptor'->>'coverage',h.output_basis->>'coverage'),coalesce(h.output_basis->'truncated','false'::jsonb),
               h.disclosure_id,r.dataset_id,i.content_id,i.input_scope->>'selection',
               i.input_scope->>'scopeKey',
               (SELECT jsonb_agg(jsonb_build_object('content',x.content_id,'selection',x.input_scope->>'selection',
                  'scopeKey',x.input_scope->>'scopeKey') ||
                  CASE WHEN x.input_scope ? 'timeBasis' THEN jsonb_build_object('timeBasis',x.input_scope->'timeBasis')
                       ELSE '{}'::jsonb END ORDER BY x.ordinal)
                  FROM service.delivery_input x WHERE x.delivery_id=h.id AND x.content_id IS NOT NULL AND h.selection_id IS NULL),
               h.selection_id,sel.release_id,sel.target_kind,sel.target_id,h.output_basis->'ports',
               h.file_manifest,CASE WHEN h.file_manifest IS NOT NULL THEN service.file_progress(h.id) END,
               h.query_basis->>'processing', h.output_basis->'provided'
        FROM service.handoff h LEFT JOIN LATERAL (SELECT * FROM service.delivery_input
          WHERE delivery_id=h.id ORDER BY ordinal,role_key LIMIT 1) i ON true
        LEFT JOIN service.selection sel ON sel.id=h.selection_id
        LEFT JOIN storage.revision r ON r.id=i.content_id
        LEFT JOIN service.delivery d ON d.id=h.id
        WHERE h.id=%s
        """,
        (ref,),
    ).fetchone()


def copy_obligations(tx, copies):
    """按实际发送位置查未决。旧交接没有物理坐标时用原内容或原提交限定上界。"""
    if not copies:
        return {}
    facts = [
        {
            "id": str(r["id"]),
            "positions": r["positions"],
            "submission": str(r["submission_id"]) if r["submission_id"] else None,
            "live": [str(c) for c in r["live"]],
            "contents": [str(c) for c in r["contents"]],
            "representations": [str(k) for k in [r["id"], *r["shared"]]],
        }
        for r in copies
    ]
    rows = tx.execute(
        """WITH copies AS (SELECT * FROM jsonb_to_recordset(%s) AS c(
        id uuid,positions bigint[],submission uuid,live uuid[],contents uuid[],representations uuid[])),
    commitments AS (
        SELECT c.id,i.release_id,i.representation_id,i.retain_until,a.domain_key,
            EXISTS(SELECT FROM service.supply_head h WHERE h.active AND h.release_id=i.release_id) AS active,
            NOT EXISTS(SELECT FROM service.selection s WHERE s.release_id=i.release_id)
               AND NOT EXISTS(SELECT FROM service.supply_stop z WHERE z.release_id=i.release_id)
               AND (r.valid_until IS NULL OR r.valid_until>statement_timestamp()) AS candidate,
            EXISTS(SELECT FROM service.selection s WHERE s.release_id=i.release_id) AS signed
        FROM copies c JOIN service.release_item i ON i.content_id=ANY(c.live) OR i.representation_id=ANY(c.representations)
        JOIN service.release r ON r.id=i.release_id JOIN governance.audit a ON a.id=r.prepared_by
        WHERE i.representation_id IS NULL OR i.representation_id=ANY(c.representations)
    ), pending AS (
        SELECT DISTINCT c.id,h.id AS handoff,a.domain_key FROM copies c CROSS JOIN service.handoff h
          JOIN service.delivery_input i ON i.delivery_id=h.id JOIN governance.audit a ON a.id=h.disclosure_id
          JOIN service.transmission t ON t.id=h.id
          WHERE t.pending AND CASE WHEN i.input_scope ? 'evaluation' THEN EXISTS (
                SELECT FROM jsonb_path_query(i.input_scope,'$.**.physical') loc
                CROSS JOIN LATERAL jsonb_array_elements_text(loc->(c.id::text)) pos
                WHERE pos::bigint=ANY(c.positions))
              WHEN i.input_scope ? 'physical' THEN EXISTS (
                SELECT FROM jsonb_array_elements_text(i.input_scope->'physical'->(c.id::text)) pos
                WHERE pos::bigint=ANY(c.positions))
                ELSE i.submission_id=c.submission OR i.content_id=ANY(c.contents) OR i.input_scope->'carriers' ? c.id::text END
    )
    SELECT c.id,
        ARRAY(SELECT domain_key FROM commitments k WHERE k.id=c.id UNION SELECT domain_key FROM pending p WHERE p.id=c.id),
        ARRAY(SELECT DISTINCT release_id FROM commitments k WHERE k.id=c.id AND k.active),
        ARRAY(SELECT DISTINCT release_id FROM commitments k WHERE k.id=c.id AND k.candidate),
        (SELECT max(retain_until) FROM commitments k WHERE k.id=c.id AND k.signed),
        ARRAY(SELECT handoff FROM pending p WHERE p.id=c.id)
    FROM copies c""",
        (Jsonb(facts),),
    )
    return {
        ref: (domains, active, candidates, until, pending)
        for ref, domains, active, candidates, until, pending in rows
    }
