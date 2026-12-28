-- 每个绑定、代次、分区只维护一处连续边界。原生游标不参与排序。
CREATE TABLE ingestion.source_progress (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id uuid NOT NULL,
    binding_revision bigint NOT NULL,
    generation text NOT NULL,
    partition_key text NOT NULL,
    mode text NOT NULL,
    confirmed_through bigint NOT NULL DEFAULT 0,
    resume_cursor text[],
    FOREIGN KEY (source_id, binding_revision) REFERENCES ingestion.binding,
    UNIQUE (source_id, binding_revision, generation, partition_key)
);

-- 只补充区间和接收时的未确认原因，正文、变更、可信重送与接收人仍由 submission 维护。
CREATE TABLE ingestion.source_segment (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    progress_id bigint NOT NULL REFERENCES ingestion.source_progress,
    submission_id uuid NOT NULL UNIQUE REFERENCES ingestion.submission,
    start_position bigint NOT NULL,
    end_position bigint NOT NULL,
    cursor_before text[],
    cursor_after text[],
    problem text
);
CREATE INDEX source_segment_history ON ingestion.source_segment (progress_id, seq);
CREATE INDEX source_segment_extent ON ingestion.source_segment (progress_id, end_position);
CREATE UNIQUE INDEX source_segment_boundary ON ingestion.source_segment (progress_id, start_position)
    WHERE problem IS NULL;
