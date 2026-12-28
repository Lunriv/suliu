-- P1 行原位保留。原件的位置相对提交，受管位置相对内容版本。
ALTER TABLE storage.representation
    DROP CONSTRAINT representation_submission_id_key,
    ALTER COLUMN submission_id DROP NOT NULL,
    ADD COLUMN content_id uuid REFERENCES storage.revision,
    ADD COLUMN active boolean NOT NULL DEFAULT true,
    ADD COLUMN logical_positions bigint[],
    ADD COLUMN decision_id uuid REFERENCES governance.audit,
    ADD COLUMN valid_until timestamptz,
    ADD COLUMN verified_at timestamptz,
    ADD COLUMN payload_bytes bigint,
    ADD COLUMN digest bytea,
    ADD CHECK (num_nonnulls(submission_id,content_id)=1),
    ADD CHECK (content_id IS NULL OR
        (decision_id IS NOT NULL AND valid_until IS NOT NULL AND
         (NOT active OR verified_at IS NOT NULL)));

ALTER TABLE storage.representation ALTER COLUMN active SET DEFAULT false;

CREATE UNIQUE INDEX selected_submission ON storage.representation(submission_id)
    WHERE active AND submission_id IS NOT NULL;
CREATE UNIQUE INDEX selected_content ON storage.representation(content_id)
    WHERE active AND content_id IS NOT NULL;

-- 只展开复用的连续段。直接指向实际成员载体，不追溯上一版的补丁链。
CREATE TABLE storage.part (
    representation_id uuid NOT NULL REFERENCES storage.representation,
    logical_start bigint NOT NULL CHECK (logical_start>=0),
    carrier_id uuid NOT NULL REFERENCES storage.representation,
    physical_start bigint NOT NULL CHECK (physical_start>=0),
    member_count bigint NOT NULL CHECK (member_count>0),
    PRIMARY KEY (representation_id,logical_start),
    CHECK (representation_id<>carrier_id)
);
CREATE INDEX shared_carrier ON storage.part(carrier_id,physical_start);
