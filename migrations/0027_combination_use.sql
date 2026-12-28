-- 组合按有向使用留据。条件使用可能没有实体判断和映射。
CREATE TABLE governance.combination_use (
    decision_id uuid PRIMARY KEY REFERENCES governance.audit,
    operation text NOT NULL CHECK (operation IN ('join','condition','value')),
    mapping_revision uuid REFERENCES model.revision,
    endpoints jsonb NOT NULL,
    grants uuid[] NOT NULL CHECK (cardinality(grants)>0),
    identity_basis jsonb
);
CREATE INDEX combinations_by_mapping ON governance.combination_use(mapping_revision) WHERE mapping_revision IS NOT NULL;
CREATE INDEX combinations_by_grant ON governance.combination_use USING gin(grants);
