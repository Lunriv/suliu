"""按分区确认连续接收区间。缺段补齐后才推进位置，不改变采用与供应选择。"""

import json
from dataclasses import asdict
from hashlib import sha256
from uuid import UUID

from .ingestion import (
    IntakeError,
    Submission,
    disputed,
    domain_of,
    locate_origin,
    outstanding,
)
from .model.segments import Segment


def receive(tx, item: Submission, part: Segment):
    binding = item.binding
    key = (binding.source, binding.revision, part.generation, part.partition)
    row = tx.execute(
        """INSERT INTO ingestion.source_progress
           (source_id,binding_revision,generation,partition_key,mode)
           VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
           RETURNING id,mode,confirmed_through,resume_cursor""",
        (*key, part.mode),
    ).fetchone()
    if not row:
        # 同一分区可能有多个独立投递方。先确定当前已证边界，再验重叠和接缝。
        row = tx.execute(
            """SELECT id,mode,confirmed_through,resume_cursor FROM ingestion.source_progress
            WHERE source_id=%s AND binding_revision=%s AND generation=%s AND partition_key=%s
            FOR UPDATE""",
            key,
        ).fetchone()
    stream, mode, through, resume = row
    before = list(part.before) if part.before else None
    after = list(part.after) if part.after else None
    if (
        mode != part.mode
        or part.start < through
        or (part.start == through and resume != before)
    ):
        raise IntakeError("segment_conflict")
    problem = None if item.batch.coverage == "complete" else item.batch.coverage
    if item.change:
        if item.change.generation != part.generation:
            raise IntakeError("segment_conflict")
        pending = outstanding(item, disputed(tx, [item.id]))
        if "revision_conflict" in pending:
            raise IntakeError("segment_conflict")
        if pending and not problem:
            problem = "unconfirmed"
    recorded = tx.execute(
        """INSERT INTO ingestion.source_segment
            (progress_id,submission_id,start_position,end_position,cursor_before,cursor_after,problem)
           SELECT %s,%s,%s,%s,%s,%s,%s
           WHERE COALESCE((
             SELECT end_position FROM ingestion.source_segment
             WHERE progress_id=%s AND problem IS NULL AND start_position<%s
             ORDER BY start_position DESC LIMIT 1
           ),0)<=%s RETURNING seq""",
        (
            stream,
            item.id,
            part.start,
            part.end,
            before,
            after,
            problem,
            stream,
            part.end,
            part.start,
        ),
    ).fetchone()
    if not recorded:
        raise IntakeError("segment_conflict")
    if problem or part.start != through:
        return
    # 补段可一次跨过多个先到的连续区间。原生边界只核相等，绝不排序。
    tx.execute(
        """WITH RECURSIVE chain(pos,marker) AS (
            SELECT %s::bigint,%s::text[]
            UNION ALL
            SELECT s.end_position,s.cursor_after FROM ingestion.source_segment s
            JOIN chain c ON s.start_position=c.pos AND s.cursor_before IS NOT DISTINCT FROM c.marker
            WHERE s.progress_id=%s AND s.problem IS NULL
        ), advanced AS (
            UPDATE ingestion.source_progress p
               SET confirmed_through=c.pos,resume_cursor=c.marker
              FROM (SELECT * FROM chain ORDER BY pos DESC LIMIT 1) c
             WHERE p.id=%s RETURNING p.id,p.confirmed_through
        )
        UPDATE ingestion.source_segment s SET problem='conflict'
        FROM advanced p WHERE s.progress_id=p.id AND s.problem IS NULL
        AND s.start_position=p.confirmed_through""",
        (part.end, after, stream, stream),
    )


def _page(ctx, key, last, ref):
    payload = json.dumps(
        [asdict(ctx.identity), ctx.domain, ctx.purpose, ctx.scope, *key, last, ref],
        sort_keys=True,
        default=str,
    )
    return f"{ref.hex}.{sha256(payload.encode()).hexdigest()}"


def progress(tx, ctx, source, revision, generation, partition, limit, cursor):
    locate_origin(tx, domain_of(ctx), "source", source, revision, stop=False)
    key = (source, revision, generation, partition)
    result = {
        "source": source,
        "bindingRevision": revision,
        "generation": generation,
        "partition": partition,
        "mode": None,
        "confirmedThrough": 0,
        "resumeCursor": None,
        "gaps": [],
        "gapsTruncated": False,
        "items": [],
        "nextCursor": None,
    }
    row = tx.execute(
        """SELECT id,mode,confirmed_through,resume_cursor
           FROM ingestion.source_progress
           WHERE source_id=%s AND binding_revision=%s AND generation=%s AND partition_key=%s
           FOR SHARE""",
        key,
    ).fetchone()
    if not row:
        if cursor:
            raise IntakeError("progress_changed")
        return result
    stream, mode, through, marker = row
    anchor = None
    if cursor:
        try:
            anchor = UUID(cursor.partition(".")[0])
        except ValueError:
            raise IntakeError("progress_changed") from None
    last, upper, offset = tx.execute(
        """SELECT max(seq),max(end_position),
              (SELECT seq FROM ingestion.source_segment WHERE progress_id=%s AND submission_id=%s)
           FROM ingestion.source_segment WHERE progress_id=%s""",
        (stream, anchor, stream),
    ).fetchone()
    if cursor and (
        not offset or offset >= last or cursor != _page(ctx, key, last, anchor)
    ):
        raise IntakeError("progress_changed")
    gaps = []
    if through < upper:
        gaps = tx.execute(
            """WITH spans AS (
               SELECT start_position AS lo,end_position AS hi FROM ingestion.source_segment
               WHERE progress_id=%s AND problem IS NULL AND start_position>=%s
               UNION ALL SELECT %s::bigint,%s::bigint
            ), bounds AS (
               SELECT lag(hi,1,%s::bigint) OVER (ORDER BY lo) AS prev,lo FROM spans
            ) SELECT prev,lo FROM bounds WHERE prev<lo ORDER BY lo LIMIT %s""",
            (stream, through, upper, upper, through, limit + 1),
        ).fetchall()
    rows = tx.execute(
        """SELECT s.submission_id,start_position,end_position,problem,i.received_at
           FROM ingestion.source_segment s JOIN ingestion.submission i ON i.id=s.submission_id
           WHERE progress_id=%s AND s.seq>%s ORDER BY s.seq LIMIT %s""",
        (stream, offset or 0, limit + 1),
    ).fetchall()
    for ref, lo, hi, problem, stamp in rows[:limit]:
        if problem:
            state = "conflict" if problem == "conflict" else "incomplete"
        else:
            state = "confirmed" if hi <= through else "waiting"
        result["items"].append(
            {
                "submission": ref,
                "start": lo,
                "end": hi,
                "receivedAt": stamp,
                "coverage": problem
                if problem in ("partial", "unknown")
                else "complete",
                "state": state,
            }
        )
    result.update(
        mode=mode,
        confirmedThrough=through,
        resumeCursor=marker,
        gaps=[{"start": lo, "end": hi} for lo, hi in gaps[:limit]],
        gapsTruncated=len(gaps) > limit,
    )
    if len(rows) > limit:
        result["nextCursor"] = _page(ctx, key, last, rows[limit - 1][0])
    return result
