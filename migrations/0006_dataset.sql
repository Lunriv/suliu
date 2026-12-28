CREATE TABLE storage.dataset (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    domain_id uuid NOT NULL REFERENCES model.domain,
    namespace text NOT NULL,
    stable_key text NOT NULL,
    model_revision uuid NOT NULL REFERENCES model.revision,
    partitions text[] NOT NULL,
    UNIQUE (domain_id,namespace,stable_key)
);

-- 要求可独立换版，历史判断始终指向当时的正文及签发依据。
CREATE TABLE storage.requirement (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    dataset_id uuid NOT NULL REFERENCES storage.dataset,
    number bigint NOT NULL,
    rules jsonb NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    approval_id uuid REFERENCES governance.audit,
    UNIQUE (dataset_id,number),
    UNIQUE (dataset_id,id)
);

CREATE TABLE storage.revision (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    dataset_id uuid NOT NULL REFERENCES storage.dataset,
    scope_key text NOT NULL,
    number bigint NOT NULL,
    model_revision uuid NOT NULL REFERENCES model.revision,
    previous_id uuid,
    coverage text NOT NULL CHECK (coverage IN ('complete','partial','unknown')),
    member_count bigint NOT NULL CHECK (member_count>=0),
    UNIQUE (dataset_id,number),
    UNIQUE (dataset_id,scope_key,id),
    UNIQUE (id,model_revision),
    FOREIGN KEY (dataset_id,scope_key,previous_id) REFERENCES storage.revision(dataset_id,scope_key,id)
);

CREATE TABLE storage.source_part (
    revision_id uuid NOT NULL REFERENCES storage.revision,
    role_key text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal>=0),
    submission_id uuid NOT NULL REFERENCES ingestion.submission,
    logical_start bigint NOT NULL CHECK (logical_start>=0),
    member_count bigint NOT NULL CHECK (member_count>=0),
    source_start bigint,
    source_positions bigint[],
    PRIMARY KEY (revision_id,role_key,ordinal),
    CHECK ((source_start IS NOT NULL AND source_start>=0 AND source_positions IS NULL)
        OR (source_start IS NULL AND source_positions IS NOT NULL AND cardinality(source_positions)=member_count))
);
CREATE INDEX parts_by_submission ON storage.source_part(submission_id,revision_id);

CREATE TABLE storage.adoption (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    dataset_id uuid NOT NULL,
    scope_key text NOT NULL,
    number bigint NOT NULL,
    revision_id uuid NOT NULL,
    previous_id uuid,
    requirement_id uuid NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    effective_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (dataset_id,scope_key,id),
    UNIQUE (dataset_id,scope_key,number),
    UNIQUE NULLS NOT DISTINCT (dataset_id,scope_key,previous_id),
    FOREIGN KEY (dataset_id,scope_key,previous_id) REFERENCES storage.adoption(dataset_id,scope_key,id),
    FOREIGN KEY (dataset_id,scope_key,revision_id) REFERENCES storage.revision(dataset_id,scope_key,id),
    FOREIGN KEY (dataset_id,requirement_id) REFERENCES storage.requirement(dataset_id,id)
);
CREATE INDEX adoption_by_revision ON storage.adoption(revision_id);
