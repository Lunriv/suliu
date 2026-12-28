-- 观察针对外部对象。调查范围内未出现某字段不等于它已被移除。
CREATE TABLE ingestion.schema_observation (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    domain_id uuid NOT NULL REFERENCES model.domain,
    namespace text NOT NULL,
    object_key text NOT NULL,
    kind text NOT NULL,
    native_id text,
    observed_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    coverage text NOT NULL CHECK (coverage IN ('complete', 'partial', 'unknown')),
    fields jsonb NOT NULL,
    limitations jsonb NOT NULL,
    evidence jsonb NOT NULL
);

CREATE INDEX observation_by_domain ON ingestion.schema_observation
    (domain_id, observed_at DESC, recorded_at DESC, id DESC);
