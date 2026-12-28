CREATE TABLE service.output_scope (
    delivery_id uuid NOT NULL REFERENCES service.handoff,
    output_key text NOT NULL,
    disclosure_id uuid NOT NULL REFERENCES governance.audit,
    supplied jsonb NOT NULL,
    PRIMARY KEY (delivery_id,output_key)
);

-- 同一输入可支持多个端。端内只记录本次依赖，角色及序号指向实际交接输入。
CREATE TABLE service.output_input (
    delivery_id uuid NOT NULL,
    output_key text NOT NULL,
    role_key text NOT NULL,
    ordinal bigint NOT NULL,
    disclosure_id uuid NOT NULL REFERENCES governance.audit,
    dependencies jsonb NOT NULL,
    PRIMARY KEY (delivery_id,output_key,role_key,ordinal),
    FOREIGN KEY (delivery_id,output_key) REFERENCES service.output_scope,
    FOREIGN KEY (delivery_id,role_key,ordinal) REFERENCES service.delivery_input
);

CREATE TABLE service.output_combination (
    delivery_id uuid NOT NULL,
    output_key text NOT NULL,
    decision_id uuid NOT NULL REFERENCES governance.combination_use,
    PRIMARY KEY (delivery_id,output_key,decision_id),
    FOREIGN KEY (delivery_id,output_key) REFERENCES service.output_scope
);
CREATE INDEX handoffs_by_combination ON service.output_combination(decision_id);
