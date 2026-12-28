-- 即席交接只存 query_basis，具名调用另可反查修订。
ALTER TABLE service.handoff ADD COLUMN calculation_id uuid REFERENCES computation.revision;
CREATE INDEX handoff_by_calculation ON service.handoff(calculation_id,id)
    WHERE calculation_id IS NOT NULL;

-- 按签发方限定的接收范围互斥；已确认未发送的交接不占用该范围。
CREATE TABLE service.disclosure_scope (
    delivery_id uuid NOT NULL REFERENCES service.handoff,
    organization text NOT NULL,
    recipient text NOT NULL,
    scope_key text NOT NULL,
    alternative text NOT NULL,
    PRIMARY KEY (delivery_id,scope_key)
);
CREATE INDEX disclosure_alternatives ON service.disclosure_scope(organization,recipient,scope_key);
