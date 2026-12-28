CREATE SCHEMA model;

CREATE TABLE model.domain (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    organization text NOT NULL,
    domain_key text NOT NULL,
    registration_basis text NOT NULL,
    UNIQUE (organization, domain_key)
);

CREATE TABLE model.definition (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    domain_id uuid NOT NULL REFERENCES model.domain,
    namespace text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('model', 'source_contract')),
    short_key text NOT NULL,
    UNIQUE (domain_id, namespace, kind, short_key)
);

CREATE TABLE model.revision (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    definition_id uuid NOT NULL REFERENCES model.definition,
    number bigint NOT NULL,
    previous_id uuid,
    label text NOT NULL,
    structure_version text NOT NULL,
    semantic_version text NOT NULL,
    body jsonb NOT NULL,
    issued_at timestamptz,
    issuance jsonb,
    UNIQUE (definition_id, number),
    UNIQUE (definition_id, id),
    FOREIGN KEY (definition_id, previous_id) REFERENCES model.revision (definition_id, id),
    CHECK ((issued_at IS NULL) = (issuance IS NULL))
);

-- 多份草稿可基于同一前版，签发时只能有一个继任者，包括首版。
CREATE UNIQUE INDEX one_successor ON model.revision (definition_id, previous_id)
    NULLS NOT DISTINCT WHERE issued_at IS NOT NULL;

CREATE TABLE model.binding (
    revision_id uuid NOT NULL REFERENCES model.revision,
    role text NOT NULL,
    ordinal bigint NOT NULL,
    target_revision uuid NOT NULL REFERENCES model.revision,
    direction text NOT NULL,
    PRIMARY KEY (revision_id, role, ordinal)
);
CREATE INDEX binding_target ON model.binding (target_revision);
