-- 一条决定只适用于一对确定的来源修订和一个用途、范围。来源代次与键由外键还原。
CREATE TABLE governance.identity_link (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    first_revision bigint NOT NULL REFERENCES ingestion.source_revision,
    second_revision bigint NOT NULL REFERENCES ingestion.source_revision,
    CHECK (first_revision < second_revision),
    purpose text NOT NULL,
    scope_key text NOT NULL,
    number bigint NOT NULL,
    UNIQUE (first_revision,second_revision,purpose,scope_key,number),
    previous_id uuid REFERENCES governance.identity_link,
    valid tstzrange NOT NULL CHECK (NOT isempty(valid)),
    known_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    action text NOT NULL CHECK (action IN ('propose','confirm','release')),
    relation text CHECK (relation IN ('same','different')),
    CHECK ((action='release') = (relation IS NULL)),
    basis text NOT NULL,
    first_audit uuid NOT NULL REFERENCES governance.audit,
    second_audit uuid NOT NULL REFERENCES governance.audit
);
