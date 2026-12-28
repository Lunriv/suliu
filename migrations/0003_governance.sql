CREATE SCHEMA governance;

-- 首次登记可先于建域。域归属由受信的授权来源确认。
CREATE TABLE governance.grant_record (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    previous uuid UNIQUE REFERENCES governance.grant_record,
    organization text NOT NULL,
    domain_key text NOT NULL,
    subject text NOT NULL,
    actor text NOT NULL,
    delegation text,
    role_key text NOT NULL,
    purpose text NOT NULL,
    definition_id uuid REFERENCES model.definition,
    revision_id uuid REFERENCES model.revision,
    source_id uuid,
    binding_revision bigint,
    submission_id uuid REFERENCES ingestion.submission,
    FOREIGN KEY (source_id,binding_revision) REFERENCES ingestion.binding MATCH FULL,
    CHECK (num_nonnulls(definition_id,revision_id,source_id,submission_id) <= 1),
    permissions jsonb NOT NULL,
    valid_from timestamptz NOT NULL,
    valid_until timestamptz NOT NULL CHECK (valid_until > valid_from),
    basis text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    closed_at timestamptz
);

-- 单个主体在同一上下文和目标下只有一份当前授权，不拼接各份授权的条件。
CREATE UNIQUE INDEX current_grant ON governance.grant_record
    (organization,domain_key,subject,purpose,actor,delegation,role_key,
     definition_id,revision_id,source_id,binding_revision,submission_id)
    NULLS NOT DISTINCT WHERE closed_at IS NULL;

CREATE TABLE governance.restriction (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    organization text NOT NULL,
    domain_key text NOT NULL,
    subject text,
    purpose text,
    action text,
    source_id uuid REFERENCES ingestion.source,
    submission_id uuid REFERENCES ingestion.submission,
    revision_id uuid REFERENCES model.revision,
    definition_id uuid REFERENCES model.definition,
    CHECK (num_nonnulls(definition_id,revision_id,source_id,submission_id) <= 1),
    field_path text[],
    valid_from timestamptz NOT NULL DEFAULT clock_timestamp(),
    valid_until timestamptz CHECK (valid_until > valid_from),
    basis text NOT NULL
);
CREATE INDEX restrictions_by_scope ON governance.restriction
    (organization,domain_key,submission_id,source_id);

CREATE TABLE governance.audit (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    happened_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    request_ref text NOT NULL,
    identity_context jsonb NOT NULL,
    domain_key text NOT NULL,
    purpose text NOT NULL,
    action text NOT NULL,
    target jsonb NOT NULL,
    grant_id uuid REFERENCES governance.grant_record,
    restriction_id uuid REFERENCES governance.restriction,
    result text NOT NULL,
    details jsonb NOT NULL
);
CREATE INDEX audit_by_grant ON governance.audit (grant_id,happened_at);
