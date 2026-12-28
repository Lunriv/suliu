CREATE SCHEMA computation;

CREATE TABLE computation.definition (
    ref uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    domain_id uuid NOT NULL REFERENCES model.domain,
    namespace text NOT NULL,
    short_key text NOT NULL,
    UNIQUE (domain_id, namespace, short_key)
);

CREATE TABLE computation.revision (
    ref uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    definition_id uuid NOT NULL REFERENCES computation.definition,
    previous_id uuid,
    number bigint NOT NULL CHECK (number > 0),
    body jsonb NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    stopped_by uuid REFERENCES governance.audit,
    UNIQUE (definition_id,ref),
    UNIQUE (definition_id,number),
    UNIQUE NULLS NOT DISTINCT (definition_id,previous_id),
    FOREIGN KEY (definition_id,previous_id) REFERENCES computation.revision(definition_id,ref),
    CHECK (ref IS DISTINCT FROM previous_id)
);

-- 未运行的固定引用与实际读取、实际贡献分别维护。
CREATE TABLE computation.dependency (
    revision_id uuid NOT NULL REFERENCES computation.revision,
    at_path text[] NOT NULL,
    model_revision uuid REFERENCES model.revision,
    mapping_revision uuid REFERENCES model.revision,
    upstream_id uuid REFERENCES computation.revision,
    upstream_port text,
    PRIMARY KEY (revision_id,at_path),
    CHECK (num_nonnulls(model_revision,mapping_revision,upstream_id)=1),
    CHECK ((upstream_id IS NULL)=(upstream_port IS NULL)),
    CHECK (upstream_id IS DISTINCT FROM revision_id)
);
CREATE INDEX depends_model ON computation.dependency(model_revision) WHERE model_revision IS NOT NULL;
CREATE INDEX depends_mapping ON computation.dependency(mapping_revision) WHERE mapping_revision IS NOT NULL;
CREATE INDEX depends_upstream ON computation.dependency(upstream_id) WHERE upstream_id IS NOT NULL;

ALTER TABLE governance.grant_record
    DROP CONSTRAINT grant_record_check,
    ADD COLUMN computation_id uuid REFERENCES computation.definition,
    ADD COLUMN calculation_id uuid REFERENCES computation.revision,
    ADD CHECK (num_nonnulls(definition_id,revision_id,source_id,submission_id,dataset_id,content_id,
                             asset_id,product_id,computation_id,calculation_id)<=1);

DROP INDEX governance.current_grant;
CREATE UNIQUE INDEX current_grant ON governance.grant_record
    (organization,domain_key,subject,purpose,actor,delegation,role_key,definition_id,revision_id,
     source_id,binding_revision,submission_id,dataset_id,content_id,asset_id,product_id,computation_id,calculation_id)
    NULLS NOT DISTINCT WHERE closed_at IS NULL;

ALTER TABLE governance.restriction
    DROP CONSTRAINT restriction_check,
    ADD COLUMN computation_id uuid REFERENCES computation.definition,
    ADD COLUMN calculation_id uuid REFERENCES computation.revision,
    ADD CHECK (num_nonnulls(definition_id,revision_id,source_id,submission_id,dataset_id,content_id,
                             computation_id,calculation_id)<=1);
