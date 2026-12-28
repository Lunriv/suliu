-- 候选失效针对清单，供应结束针对一次选择。禁令由原治理审计关联。
ALTER TABLE service.selection ADD UNIQUE (id,release_id);
CREATE TABLE service.supply_stop (
    release_id uuid NOT NULL REFERENCES service.release,
    selection_id uuid UNIQUE,
    decision_id uuid NOT NULL REFERENCES governance.audit,
    effective_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    allow_prepared boolean NOT NULL DEFAULT false,
    FOREIGN KEY (selection_id,release_id) REFERENCES service.selection(id,release_id),
    CHECK (selection_id IS NOT NULL OR NOT allow_prepared)
);
CREATE UNIQUE INDEX cancelled_candidate ON service.supply_stop(release_id) WHERE selection_id IS NULL;
CREATE INDEX stops_by_decision ON service.supply_stop(decision_id);

-- 必须先取最后一次选择，再排除已经结束的范围，不能恢复上次供应。
CREATE OR REPLACE VIEW service.supply_head AS
SELECT h.*, (r.valid_until IS NULL OR statement_timestamp()<r.valid_until)
    AND NOT EXISTS (SELECT FROM service.supply_stop z WHERE z.selection_id=h.id) AS active
FROM (
    SELECT DISTINCT ON (target_kind,target_id,purpose,recipient)
        target_kind,target_id,purpose,recipient,number,id,release_id,scope_key
    FROM service.selection
    ORDER BY target_kind,target_id,purpose,recipient,number DESC
) h JOIN service.release r ON r.id=h.release_id;
