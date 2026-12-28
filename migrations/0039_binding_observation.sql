-- 一次观察可供多版绑定引用。此表记录确认依据，不推断成员或字段上的实际贡献。
CREATE TABLE ingestion.binding_observation (
    source_id uuid NOT NULL,
    binding_revision bigint NOT NULL,
    observation_id uuid NOT NULL REFERENCES ingestion.schema_observation,
    field_mappings jsonb NOT NULL,
    PRIMARY KEY (source_id, binding_revision, observation_id),
    FOREIGN KEY (source_id, binding_revision) REFERENCES ingestion.binding
);
CREATE INDEX binding_by_observation ON ingestion.binding_observation (observation_id);
