-- 由原接收方明确指定一次交付的外部去向。签收、使用和效果仍由独立材料证明。
CREATE TABLE service.delivery_destination (
    delivery_id uuid PRIMARY KEY REFERENCES service.delivery,
    observation_id uuid NOT NULL REFERENCES ingestion.schema_observation,
    dataset_version text NOT NULL,
    field_mappings jsonb NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.audit
);
