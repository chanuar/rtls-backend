-- Opcional, despues de migrate_positions.sql: mueve a positions_archive las posiciones no finitas
-- para que la API deje de omitirlas y avisar en cada consulta. No toca ranges. Se puede repetir.
BEGIN;
SET LOCAL lock_timeout = '10s';
WITH moved AS (
    DELETE FROM positions WHERE NOT greatest(abs(x), abs(y), abs(z), abs(quality)) < 'Infinity'
    RETURNING *
)
INSERT INTO positions_archive (id, tag_id, ts, x, y, z, quality, n_anchors, reason)
SELECT id, tag_id, ts, x, y, z, quality, n_anchors, 'non_finite' FROM moved;
ALTER TABLE positions VALIDATE CONSTRAINT positions_finite;
COMMIT;
SELECT reason, count(*) FROM positions_archive GROUP BY reason ORDER BY reason;
