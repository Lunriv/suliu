-- 只沿本分支的修订与迁移查已采用的成员资格。普通接替不继承前版的缺席判断。
-- 时间点为空时取确定内容；时点重述按该次选版和原有效区间取证，不读载荷。
CREATE FUNCTION storage.membership_basis(head uuid, valid_at timestamptz DEFAULT NULL)
RETURNS TABLE(submission_id uuid, membership text, positions bigint[])
LANGUAGE plpgsql STABLE AS $$
BEGIN
RETURN QUERY
WITH RECURSIVE chain AS (
    SELECT id,number,model_revision,previous_id,correction_id,changes
    FROM storage.revision WHERE id=head
    UNION ALL
    SELECT r.id,r.number,r.model_revision,r.previous_id,r.correction_id,r.changes
    FROM chain c JOIN storage.revision r ON r.id=c.previous_id
    WHERE c.correction_id IS NOT NULL OR c.model_revision<>r.model_revision
), applied AS (
    SELECT c.number,s.id,s.source_id,s.change->>'generation' AS generation,
           s.change->>'action' AS action,s.change->'references' AS refs,c.changes
    FROM chain c JOIN ingestion.submission s ON s.id=c.correction_id
    WHERE valid_at IS NULL OR tstzrange((s.change->>'valid_from')::timestamptz,
        (s.change->>'valid_until')::timestamptz,'[)') @> valid_at
), current_scope AS (
    SELECT *,max(number) FILTER (WHERE action='replace')
        OVER (PARTITION BY source_id,generation) AS last_replace
    FROM applied
), occurrences AS (
    SELECT a.id,a.action,a.source_id,a.generation,a.number,
           (d->>'incoming')::int AS pos,a.refs->((d->>'incoming')::int)->>'source_key' AS key
    FROM current_scope a CROSS JOIN LATERAL jsonb_array_elements(a.changes) d
    WHERE (a.last_replace IS NULL OR a.number>=a.last_replace)
      AND d->>'effect'<>'pending' AND d->>'incoming' IS NOT NULL
)
SELECT r.id,'remove',array_agg(r.pos::bigint ORDER BY r.pos)
FROM occurrences r WHERE r.action='remove' AND NOT EXISTS (
    SELECT FROM occurrences newer WHERE newer.source_id=r.source_id
      AND newer.generation=r.generation AND newer.number>r.number AND newer.key=r.key)
GROUP BY r.id
UNION ALL
-- 完整性由整次来件证明。不能借用幸存成员的字段或位置来表示缺席。
SELECT id,'replace','{}'::bigint[] FROM current_scope WHERE number=last_replace;
END;
$$;

-- 只有不依赖投影字段的来源才足以按整端停止供应。
CREATE FUNCTION storage.required_sources(content uuid)
RETURNS TABLE(submission_id uuid) LANGUAGE sql STABLE AS $$
    SELECT submission_id FROM storage.source_part WHERE revision_id=content AND field_paths IS NULL
    UNION SELECT submission_id FROM storage.membership_basis(content)
$$;
