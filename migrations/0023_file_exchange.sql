-- 先登记候选，核实对象版之后才在 U02 事务内绑定非活动表示。一个卷是一个处置单位。
CREATE TABLE storage.original (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    prepared_by uuid NOT NULL REFERENCES governance.audit,
    endpoint text NOT NULL,
    bucket text NOT NULL,
    volume integer NOT NULL,
    first_member bigint NOT NULL,
    members bigint NOT NULL,
    version text,
    representation_id uuid UNIQUE REFERENCES storage.representation,
    isolated_by uuid REFERENCES storage.disposal,
    removing_by uuid REFERENCES governance.audit,
    removed_by uuid REFERENCES storage.disposal,
    CHECK (representation_id=id),
    CHECK ((representation_id IS NULL)=(version IS NULL))
);

-- 清单随原交接固定。沿用每次实际披露决定区分续领和重传，不在此保存输出值。
ALTER TABLE service.handoff ADD COLUMN file_manifest jsonb;
CREATE TABLE service.file_attempt (
    disclosure_id uuid PRIMARY KEY REFERENCES governance.audit,
    delivery_id uuid NOT NULL REFERENCES service.handoff,
    volume integer NOT NULL CHECK (volume>=0),
    body_digest bytea NOT NULL,
    interruption text CHECK (interruption IN ('not_started','headers_only','body_unknown')),
    observed_bytes bigint,
    confirmed_at timestamptz
);
CREATE INDEX attempts_by_delivery ON service.file_attempt(delivery_id,volume);

CREATE FUNCTION service.file_progress(ref uuid) RETURNS jsonb LANGUAGE sql STABLE AS $$
    SELECT jsonb_build_object(
        'confirmed',coalesce(array_agg(DISTINCT volume ORDER BY volume) FILTER (WHERE confirmed_at IS NOT NULL),'{}'),
        'pending',coalesce(array_agg(DISTINCT volume ORDER BY volume) FILTER (
            WHERE confirmed_at IS NULL AND (interruption IS NULL OR interruption='body_unknown')),'{}'),
        'attempts',count(*),
        'lastAttempt',(SELECT jsonb_build_object('number',t.volume,'observedBytes',t.observed_bytes,
             'observation',CASE WHEN t.confirmed_at IS NOT NULL THEN 'complete'
                                ELSE coalesce(t.interruption,'unconfirmed') END)
           FROM service.file_attempt t JOIN governance.audit a ON a.id=t.disclosure_id
           WHERE t.delivery_id=ref ORDER BY a.happened_at DESC,t.disclosure_id LIMIT 1))
    FROM service.file_attempt WHERE delivery_id=ref
$$;

CREATE FUNCTION service.pending_file(ref uuid) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS(SELECT FROM service.file_attempt WHERE delivery_id=ref
        AND confirmed_at IS NULL AND (interruption IS NULL OR interruption='body_unknown'))
$$;
