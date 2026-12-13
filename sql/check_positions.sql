-- Inventario previo a migrate_positions.sql. No cambia ningun dato.
BEGIN;
CREATE TEMP VIEW position_copies AS
SELECT checked.*, count(*) OVER round AS copies, id = first_value(id) OVER preferred AS keep,
       CASE WHEN finite THEN sqrt((x - first_value(x) OVER preferred) ^ 2
                                + (y - first_value(y) OVER preferred) ^ 2) END AS metres_to_kept
FROM (
    SELECT *, greatest(abs(x), abs(y), abs(z), abs(quality)) < 'Infinity' AS finite FROM positions
) AS checked
WINDOW round AS (PARTITION BY tag_id, ts),
       preferred AS (PARTITION BY tag_id, ts ORDER BY finite DESC, id);

\echo 'Posiciones duplicadas por tag (metros respecto a la copia que se conservaria)'
SELECT tag_id, count(DISTINCT ts) AS rounds, count(*) FILTER (WHERE NOT keep) AS rows_to_archive,
       round(avg(metres_to_kept) FILTER (WHERE NOT keep)::numeric, 3) AS avg_metres,
       round(max(metres_to_kept) FILTER (WHERE NOT keep)::numeric, 3) AS max_metres,
       min(ts) AS first_ts, max(ts) AS last_ts
FROM position_copies WHERE copies > 1 GROUP BY tag_id ORDER BY tag_id;

\echo 'Las 20 rondas con mas diferencia entre copias'
SELECT c.tag_id, c.ts, c.id, round(c.x::numeric, 3) AS x, round(c.y::numeric, 3) AS y,
       round(c.quality::numeric, 3) AS quality, c.n_anchors, c.keep,
       round(c.metres_to_kept::numeric, 3) AS metres_to_kept
FROM position_copies c JOIN (
    SELECT tag_id, ts, max(metres_to_kept) AS spread
    FROM position_copies WHERE copies > 1 GROUP BY tag_id, ts ORDER BY spread DESC NULLS LAST LIMIT 20
) AS widest USING (tag_id, ts)
ORDER BY widest.spread DESC NULLS LAST, c.tag_id, c.ts, c.keep DESC, c.id;

\echo 'Posiciones no finitas por tag: la API no puede devolver los periodos que las contienen'
SELECT tag_id, count(*) AS rows, min(ts) AS first_ts, max(ts) AS last_ts
FROM position_copies WHERE NOT finite GROUP BY tag_id ORDER BY tag_id;

\echo 'Rangos duplicados por tag: solo informativo, la migracion no toca ranges'
SELECT tag_id, count(*) AS duplicated_measurements, sum(copies - 1) AS extra_rows
FROM (SELECT tag_id, count(*) AS copies FROM ranges GROUP BY tag_id, anchor_id, ts HAVING count(*) > 1) AS repeated
GROUP BY tag_id ORDER BY tag_id;
ROLLBACK;
