-- 同一交接保留首领依据。多端续领只补其余端口的当次披露引用。
CREATE TABLE service.attempt_port (
    attempt_id uuid NOT NULL REFERENCES service.file_attempt,
    role_key text NOT NULL,
    ordinal bigint NOT NULL,
    disclosure_id uuid UNIQUE NOT NULL REFERENCES governance.audit,
    PRIMARY KEY (attempt_id, role_key, ordinal)
);

-- “有实发”和“还有未证传输”可以同时成立。无正文和缺卷都不构成未证传输。
CREATE VIEW service.transmission AS
SELECT h.id, d.confirmed_at, d.body_bytes,
       CASE WHEN h.file_manifest IS NOT NULL THEN service.pending_file(h.id)
            ELSE d.id IS NULL AND (h.interruption IS NULL OR h.interruption='body_unknown')
       END AS pending
FROM service.handoff h LEFT JOIN service.delivery d ON d.id=h.id;

-- 按交接串行合并并发卷。只确认本次发送，重传不重复计入已证字节。
CREATE FUNCTION service.observe_file(ref uuid, attempt uuid, fault text, sent bigint)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    part integer;
BEGIN
    PERFORM FROM service.handoff WHERE id=ref FOR UPDATE;
    UPDATE service.file_attempt SET interruption=fault, observed_bytes=sent,
        confirmed_at=CASE WHEN fault IS NULL THEN clock_timestamp() END
        WHERE disclosure_id=attempt AND delivery_id=ref RETURNING volume INTO STRICT part;
    IF fault IS NULL THEN
        IF EXISTS (SELECT FROM service.file_attempt WHERE delivery_id=ref AND volume=part
                   AND disclosure_id<>attempt AND confirmed_at IS NOT NULL) THEN
            UPDATE service.delivery SET confirmed_at=clock_timestamp() WHERE id=ref;
        ELSE
            INSERT INTO service.delivery(id,body_bytes) VALUES(ref,sent)
            ON CONFLICT(id) DO UPDATE SET body_bytes=service.delivery.body_bytes+excluded.body_bytes,
                confirmed_at=excluded.confirmed_at;
        END IF;
    ELSE
        UPDATE service.handoff SET interruption=fault,observed_bytes=sent
            WHERE id=ref AND NOT EXISTS(SELECT FROM service.delivery WHERE id=ref);
    END IF;
END
$$;

-- 保留原始读取决定与每次传输的对应。旧多端续领缺失的附属端证明保持未知。
CREATE VIEW service.attempt_evidence AS
SELECT f.delivery_id,f.volume,f.confirmed_at,f.interruption,f.disclosure_id AS attempt,
       i.role_key,i.ordinal, a.id AS disclosure, a.grant_id,
       r.id AS read_decision,r.details AS read_basis,issued.happened_at
FROM service.file_attempt f
JOIN service.handoff h ON h.id=f.delivery_id
JOIN service.delivery_input i ON i.delivery_id=h.id
JOIN governance.audit issued ON issued.id=f.disclosure_id
LEFT JOIN service.attempt_port p ON (p.attempt_id,p.role_key,p.ordinal)=(f.disclosure_id,i.role_key,i.ordinal)
LEFT JOIN governance.audit a ON a.id=CASE
    WHEN i.disclosure_id IS NULL OR i.disclosure_id=h.disclosure_id THEN f.disclosure_id
    WHEN f.disclosure_id=h.disclosure_id THEN i.disclosure_id
    ELSE p.disclosure_id END
LEFT JOIN governance.audit r ON r.id=(a.details->>'read_decision')::uuid;

-- 在原交接的输出坐标上求交。位置来自实用切面，不能借用当前物理行序。
CREATE FUNCTION service.affected_outputs(
    piece jsonb, input_scope jsonb, basis jsonb, input_role text, input_ordinal bigint,
    requested bigint, by_content boolean, indirect boolean
) RETURNS SETOF bigint LANGUAGE sql IMMUTABLE AS $$
    WITH inputs AS (
        SELECT CASE WHEN piece ? 'slicePositions' THEN (piece->'slicePositions'->>(n-1)::int)::bigint
                    WHEN piece ? 'logical' THEN (input_scope->>'offset')::bigint
                         + (piece->'logical'->>(n-1)::int)::bigint
                    ELSE pos::bigint END AS value
        FROM jsonb_array_elements_text(piece->'positions') WITH ORDINALITY v(pos,n)
        WHERE requested IS NULL OR requested = CASE WHEN by_content
            THEN (piece->'logical'->>(n-1)::int)::bigint ELSE pos::bigint END
    ), ports AS (
        SELECT p->>'role' AS role,(p->>'ordinal')::bigint AS ordinal,
            coalesce(sum((p->>'members')::bigint) OVER (ORDER BY n ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),0)::bigint AS start_at
        FROM jsonb_array_elements(basis->'ports') WITH ORDINALITY v(p,n)
    ), output AS (
        SELECT coalesce(input_scope->'output',basis) AS detail,
            coalesce((SELECT start_at FROM ports WHERE role=input_role AND ordinal=input_ordinal),0) AS start_at
    )
    SELECT start_at+n-1
    FROM output CROSS JOIN LATERAL jsonb_array_elements_text(detail->'positions') WITH ORDINALITY v(pos,n)
    WHERE indirect OR piece ? 'membership' OR pos::bigint IN (SELECT value FROM inputs)
       OR EXISTS (SELECT FROM jsonb_array_elements_text(detail->'duplicates'->pos) dupe
                  WHERE dupe::bigint IN (SELECT value FROM inputs))
$$;
