"""U03 可见范围内的精确检索，按原输入和解析版本确定可复核的单元。"""

from psycopg.types.json import Jsonb

from .analytics_io import audience, authorize, digest, document, note_exposure, prepare
from .computation.plan import CalculationError, bind_slice
from .computation.retrieval import (
    RRF_SMOOTHING,
    SEMANTIC_VERSION,
    SPLIT_VERSION,
    Space,
    affected,
    rank,
    units_for,
    vector_extension,
)
from .sources import Sources


def register_space(tx, sources: Sources, item, space: Space):
    ctx = sources.ctx
    basis = authorize(tx, ctx, "register_search_space")
    prepared = prepare(tx, sources, item, space.fields)
    space.check(bind_slice(prepared.plan, prepared.fixed, item.role, 0).descriptor)
    revision = prepared.item.revision
    row = tx.execute(
        """INSERT INTO storage.search_space
           (domain_id, model_revision, purpose, space_key, definition, decision_id)
           SELECT id,%s,%s,%s,%s,%s FROM model.domain
           WHERE organization=%s AND domain_key=%s
           ON CONFLICT DO NOTHING RETURNING id""",
        (
            revision,
            ctx.purpose,
            space.key,
            Jsonb(document(space)),
            basis,
            ctx.identity.organization,
            ctx.domain,
        ),
    ).fetchone()
    if not row:
        raise CalculationError("version_conflict")
    return {"space": row[0], "revision": revision}


def _space(tx, ctx, ref):
    row = tx.execute(
        """SELECT s.definition, s.model_revision FROM storage.search_space s
           JOIN model.domain d ON s.domain_id=d.id
           WHERE s.id=%s AND s.purpose=%s AND d.organization=%s AND d.domain_key=%s""",
        (ref, ctx.purpose, ctx.identity.organization, ctx.domain),
    ).fetchone()
    if not row:
        raise CalculationError("not_found")
    return Space.model_validate(row[0]), row[1]


def _build(tx, ctx, prepared, observed, units, scheme, decision, space_id, expected):
    # 输入、可见集合、解析、空间或物理运算版本变化时，上一版定位不能接着使用。
    fingerprint = digest(
        {
            "audience": audience(ctx),
            "scope": prepared.key,
            "actual": observed.read.positions,
            "values": digest(observed.read.members),
            "scheme": scheme,
            "space": str(space_id) if space_id else None,
        }
    )
    row = tx.execute(
        """INSERT INTO storage.search_build
           (fingerprint,model_revision,space_id,scheme,decision_id)
           VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (fingerprint) DO NOTHING RETURNING id""",
        (fingerprint, observed.item.revision, space_id, Jsonb(scheme), decision),
    ).fetchone()
    if row:
        ref = row[0]
    else:
        ref = tx.execute(
            "SELECT id FROM storage.search_build WHERE fingerprint=%s", (fingerprint,)
        ).fetchone()[0]
    if expected and expected != ref:
        raise CalculationError("version_conflict")
    if row:
        # 同一可见切面只在构建时登记一次，后续翻页沿用已登记的观察。
        note_exposure(tx, prepared, observed)
    if row and units:
        tx.execute(
            """INSERT INTO storage.search_unit
               SELECT %s,i-1,record_no,lo,hi FROM
               unnest(%s::bigint[],%s::bigint[],%s::bigint[]) WITH ORDINALITY s(record_no,lo,hi,i)""",
            (
                ref,
                [unit.record for unit in units],
                [unit.start if unit.text is not None else None for unit in units],
                [unit.end if unit.text is not None else None for unit in units],
            ),
        )
        indexed = {u.record for u in units}
        contributors = [
            {
                "record_no": i,
                "contributor": j,
                **origin.coordinate,
                "position": origin.position,
                "paths": sorted(origin.paths),
            }
            for i, origins in enumerate(observed.origins())
            if i in indexed
            for j, origin in enumerate(origins)
        ]
        tx.execute(
            """INSERT INTO storage.search_origin
               SELECT %s,* FROM jsonb_to_recordset(%s)
               AS s(record_no bigint, contributor bigint, submission_id uuid, content_id uuid, position bigint, paths jsonb)""",
            (ref, Jsonb(contributors)),
        )
    return ref


def _resume(tx, after, proof):
    """只沿已确认发出的上一页继续。身份与获准切面已绑定在本轮重核的构建里。"""
    if not after:
        return 0
    row = tx.execute(
        """SELECT (h.query_basis#>>'{basis,lastRank}')::bigint
           FROM service.handoff h JOIN service.transmission t ON t.id=h.id
           WHERE h.id=%s AND t.confirmed_at IS NOT NULL AND h.query_basis @> %s""",
        (after, Jsonb({"processing": "search", "basis": proof | {"truncated": True}})),
    ).fetchone()
    if not row or row[0] is None:
        raise CalculationError("version_conflict")
    return row[0]


def retrieve(tx, sources: Sources, search):
    ctx = sources.ctx
    settings = sources.db.settings
    decision = authorize(tx, ctx, "search")
    space_id = search.vector.space if search.vector else None
    space, revision = _space(tx, ctx, space_id) if space_id else (None, None)
    prepared = prepare(
        tx, sources, search.inputs[0], search.fields(space), search.filter
    )
    if revision and prepared.item.revision != revision:
        raise CalculationError("incompatible_space")
    if search.limit > settings.max_members and "limit" in search.model_fields_set:
        raise CalculationError("output_limit")
    extension = vector_extension(tx) if space else None
    obs = prepared.evaluate(tx, sources)
    # 先完整应用授权、内部与公开筛选。候选生成和排名都只使用这一批行。
    units, counts = units_for(
        search, space, obs.result, settings.max_members, settings.max_response_bytes
    )
    scheme = {
        "split": SPLIT_VERSION,
        "chunks": document(search.chunks) if search.chunks else None,
        "media": document(search.media) if search.media else None,
        "lexical": search.lexical_version,
        "match": search.match if search.query else None,
        "semantic": SEMANTIC_VERSION if space else None,
        "rrfSmoothing": RRF_SMOOTHING if search.method == "hybrid" else None,
        "pgvector": extension[1] if extension else None,
        "postgres": tx.execute("SHOW server_version_num").fetchone()[0],
    }
    build = _build(
        tx, ctx, prepared, obs, units, scheme, decision, space_id, search.expected_build
    )
    ranked = rank(tx, units, search, space, extension)
    proof = {
        "build": str(build),
        "queryDigest": digest(
            {
                "query": search.query,
                "vector": document(search.vector) if search.vector else None,
                "change": document(search.change) if search.change else None,
            }
        ),
        "rankingDigest": digest(
            [(v.unit, v.score, v.text_rank, v.vector_rank) for v in ranked]
        ),
    }
    offset = _resume(tx, search.after, proof)
    chosen = ranked[offset : offset + search.limit]
    last = offset + len(chosen)
    counts.update(candidates=len(ranked), returned=len(chosen))
    order = "asc" if search.method == "vector" and space.metric == "l2" else "desc"
    result = []
    output = []
    for n, hit in enumerate(chosen, offset + 1):
        unit = units[hit.unit]
        basis = {
            "unit": hit.unit,
            "rank": n,
            "score": hit.score,
            "textRank": hit.text_rank,
            "vectorRank": hit.vector_rank,
        }
        result.append(basis | {"text": unit.text, "location": unit.location()})
        output.append(basis)
    change = affected(units, search.change, obs.read.members) if search.change else None
    ranking = {
        "method": search.method,
        "match": search.match if search.query else None,
        "metric": space.metric if space else None,
        "order": order,
        "tieBreak": "authorized_record_then_offset",
        "rrfSmoothing": RRF_SMOOTHING if search.method == "hybrid" else None,
    }
    response = {
        "kind": "search",
        "resolvedInputs": [obs.item],
        "build": build,
        "space": space_id,
        "ranking": ranking,
        "counts": counts,
        "exact": True,
        "result": result,
        "coverage": obs.result.descriptor.coverage,
        "truncated": last < len(ranked),
        "affectedUnits": change,
    }
    evidence = {
        "actions": ["search"],
        "method": search.method,
        "ranking": ranking,
        **proof,
        "after": str(search.after) if search.after else None,
        "lastRank": last,
        "limit": search.limit,
        "counts": counts,
        "members": len(chosen),
        "truncated": response["truncated"],
        "outputs": output,
        "affectedUnits": change,
    }
    return obs, response, evidence
