-- 输入位置数组按同一序号对齐，重复贡献按组展开一次。避免每个输出都重新解压交付依据。
CREATE OR REPLACE FUNCTION service.affected_outputs(
    piece jsonb, input_scope jsonb, basis jsonb, input_role text, input_ordinal bigint,
    requested bigint, by_content boolean, indirect boolean
) RETURNS SETOF bigint LANGUAGE sql IMMUTABLE AS $$
    WITH coordinates AS MATERIALIZED (
        SELECT piece->'positions' AS positions,piece->'logical' AS logical,
            piece->'slicePositions' AS slices,(input_scope->>'offset')::bigint AS origin
    ), inputs AS (
        SELECT CASE WHEN slices IS NOT NULL THEN slice_position::bigint
                    WHEN logical IS NOT NULL THEN origin + logical_position::bigint
                    ELSE source_position::bigint END AS value
        FROM coordinates CROSS JOIN LATERAL ROWS FROM (
            jsonb_array_elements_text(positions),
            jsonb_array_elements_text(logical),
            jsonb_array_elements_text(slices)
        ) AS v(source_position,logical_position,slice_position)
        WHERE requested IS NULL OR requested = CASE WHEN by_content
            THEN logical_position::bigint ELSE source_position::bigint END
    ), ports AS (
        SELECT p->>'role' AS role,(p->>'ordinal')::bigint AS ordinal,
            coalesce(sum((p->>'members')::bigint) OVER (ORDER BY n ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),0)::bigint AS start_at
        FROM jsonb_array_elements(basis->'ports') WITH ORDINALITY v(p,n)
    ), output AS (
        SELECT coalesce(input_scope->'output',basis) AS detail,indirect OR piece ? 'membership' AS all_rows,
            coalesce((SELECT start_at FROM ports WHERE role=input_role AND ordinal=input_ordinal),0) AS start_at
    ), affected AS (
        SELECT value FROM inputs
        UNION ALL
        SELECT g.key::bigint FROM output
        CROSS JOIN LATERAL jsonb_each(detail->'duplicates') g
        CROSS JOIN LATERAL jsonb_array_elements_text(g.value) dupe
        WHERE dupe::bigint IN (SELECT value FROM inputs)
    )
    SELECT start_at+n-1
    FROM output CROSS JOIN LATERAL jsonb_array_elements_text(detail->'positions') WITH ORDINALITY v(pos,n)
    WHERE all_rows OR pos::bigint IN (SELECT value FROM affected)
$$;
