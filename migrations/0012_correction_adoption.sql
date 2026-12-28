-- 主段固定成员的当前源修订。局部修改才需要同范围的其他字段贡献。
ALTER TABLE storage.source_part
    ADD COLUMN field_paths jsonb,
    ADD COLUMN supplement boolean NOT NULL DEFAULT false,
    ADD CHECK (NOT supplement OR field_paths IS NOT NULL);

-- 只存发生变化的对应及其范围。即使结果为空也能定位移除或权威缺席的依据。
ALTER TABLE storage.revision
    ADD COLUMN correction_id uuid REFERENCES ingestion.submission,
    ADD COLUMN changes jsonb,
    ADD CHECK ((correction_id IS NULL)=(changes IS NULL));

-- 仅对声明有效期的源事实形成认知区间。两个目标引用同一事实只确认一次。
CREATE TABLE ingestion.recognition (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    submission_id uuid NOT NULL REFERENCES ingestion.submission,
    known_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX recognition_submission ON ingestion.recognition(submission_id);
ALTER TABLE ingestion.source_revision ADD COLUMN recognized bigint REFERENCES ingestion.recognition;
CREATE TABLE ingestion.source_period (
    revision_id bigint NOT NULL REFERENCES ingestion.source_revision,
    valid tstzrange NOT NULL CHECK (NOT isempty(valid)),
    known_from bigint NOT NULL REFERENCES ingestion.recognition,
    known_until bigint REFERENCES ingestion.recognition,
    PRIMARY KEY (revision_id,known_from,valid),
    CHECK (known_until IS NULL OR known_until>known_from)
);

-- 0011 仅允许把变化契约的追加作为种子。多目标重复选用只取首次实际采用。
WITH seeds AS (
    SELECT DISTINCT ON (o.revision_id) o.revision_id,o.submission_id,a.effective_at,
           tstzrange((s.change->>'valid_from')::timestamptz,
                     (s.change->>'valid_until')::timestamptz,'[)') AS valid
    FROM ingestion.revision_occurrence o
    JOIN ingestion.submission s ON s.id=o.submission_id
    JOIN storage.source_part p ON p.submission_id=o.submission_id
      AND (o.position=ANY(p.source_positions)
           OR (o.position>=p.source_start AND o.position<p.source_start+p.member_count))
    JOIN storage.adoption a ON a.revision_id=p.revision_id
    WHERE s.change->>'valid_from' IS NOT NULL
    ORDER BY o.revision_id,a.effective_at,a.number,o.submission_id
), first_use AS (
    INSERT INTO ingestion.recognition(submission_id,known_at)
    SELECT DISTINCT submission_id,effective_at FROM seeds ORDER BY effective_at,submission_id
    RETURNING id,submission_id,known_at
), accepted AS (
    UPDATE ingestion.source_revision r SET recognized=k.id
    FROM seeds s JOIN first_use k ON (k.submission_id,k.known_at)=(s.submission_id,s.effective_at)
    WHERE r.id=s.revision_id
    RETURNING r.id,r.recognized,s.valid
)
INSERT INTO ingestion.source_period(revision_id,valid,known_from)
SELECT id,valid,recognized FROM accepted;
