-- 交接直接读取产物时使用该端的实际描述，不伪造来源模型或上游重读。
ALTER TABLE service.delivery_input
    DROP CONSTRAINT delivery_input_check,
    ALTER COLUMN model_revision DROP NOT NULL,
    ADD COLUMN result_id uuid REFERENCES computation.result,
    ADD CHECK (num_nonnulls(submission_id,content_id,result_id)=1
        AND (submission_id IS NULL)=(contract_revision IS NULL)
        AND (result_id IS NULL)=(model_revision IS NOT NULL));

CREATE INDEX delivery_by_result ON service.delivery_input(result_id,delivery_id) WHERE result_id IS NOT NULL;

-- 一个输出端可以对应多个实际卷，领取时仍核对原交接。
CREATE TABLE service.volume_scope (
    delivery_id uuid NOT NULL,
    output_key text NOT NULL,
    volume integer NOT NULL CHECK (volume>=0),
    positions bigint[] NOT NULL,
    PRIMARY KEY (delivery_id,output_key,volume),
    FOREIGN KEY (delivery_id,output_key) REFERENCES service.output_scope
);
