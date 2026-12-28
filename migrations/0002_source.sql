CREATE SCHEMA ingestion;
CREATE SCHEMA storage;

CREATE TABLE ingestion.source (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    domain_id uuid NOT NULL REFERENCES model.domain,
    source_key text NOT NULL,
    protocol text NOT NULL CHECK (protocol = 'json'),
    trusted_keys boolean NOT NULL,
    UNIQUE (domain_id, source_key)
);

-- 每版适用于生效后新受理的整批。历史提交始终通过联合外键定位。
CREATE TABLE ingestion.binding (
    source_id uuid NOT NULL REFERENCES ingestion.source,
    revision bigint NOT NULL,
    contract_revision uuid NOT NULL REFERENCES model.revision,
    effective_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    evidence jsonb NOT NULL,
    PRIMARY KEY (source_id, revision)
);
CREATE INDEX binding_by_contract ON ingestion.binding (contract_revision);

CREATE TABLE ingestion.submission (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_id uuid NOT NULL,
    binding_revision bigint NOT NULL,
    subject text NOT NULL,
    submission_key text,
    content_digest bytea,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    received bigint NOT NULL,
    expected bigint,
    acceptance jsonb NOT NULL,
    FOREIGN KEY (source_id,binding_revision)
        REFERENCES ingestion.binding (source_id,revision)
);
-- 来源决定组织和编号范围，当前只有一次性 JSON 送达这一种动作。
CREATE UNIQUE INDEX trusted_submission ON ingestion.submission
    (source_id,subject,submission_key) WHERE submission_key IS NOT NULL;

CREATE TABLE ingestion.reconciliation (
    submission_id uuid PRIMARY KEY REFERENCES ingestion.submission,
    conflicts jsonb NOT NULL,
    unknowns jsonb NOT NULL
);

-- P1 的唯一布局按模型局部键原样映射，覆盖提交中的所有实收位置。
CREATE TABLE storage.representation (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    submission_id uuid NOT NULL UNIQUE REFERENCES ingestion.submission,
    layout text NOT NULL
);

CREATE TABLE storage.member (
    representation_id uuid NOT NULL REFERENCES storage.representation,
    position bigint NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY (representation_id,position)
);
