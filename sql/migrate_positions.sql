-- Una posicion por tag e instante y solo valores finitos, en una base ya existente.
-- Ejecutar antes check_positions.sql. Se puede repetir sin efecto adicional.
-- Conserva la primera copia finita de cada ronda y mueve las demas a positions_archive.
-- No toca ranges ni las posiciones no finitas sin duplicar (ver archive_non_finite_positions.sql).
BEGIN;
SET LOCAL lock_timeout = '10s';
LOCK TABLE positions IN ACCESS EXCLUSIVE MODE;

CREATE TABLE IF NOT EXISTS positions_archive (
    LIKE positions,
    reason      TEXT NOT NULL,
    archived_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

WITH ranked AS (
    SELECT id, row_number() OVER (
        PARTITION BY tag_id, ts
        ORDER BY greatest(abs(x), abs(y), abs(z), abs(quality)) < 'Infinity' DESC, id
    ) AS copy
    FROM positions
), moved AS (
    DELETE FROM positions USING ranked WHERE positions.id = ranked.id AND ranked.copy > 1
    RETURNING positions.*
)
INSERT INTO positions_archive (id, tag_id, ts, x, y, z, quality, n_anchors, reason)
SELECT id, tag_id, ts, x, y, z, quality, n_anchors, 'duplicate' FROM moved;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid = 'positions'::regclass AND conname = 'positions_tag_ts_key') THEN
        ALTER TABLE positions ADD CONSTRAINT positions_tag_ts_key UNIQUE (tag_id, ts);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid = 'positions'::regclass AND conname = 'positions_finite') THEN
        -- NOT VALID: se exige a las filas nuevas sin rechazar las ya guardadas.
        ALTER TABLE positions ADD CONSTRAINT positions_finite
            CHECK (greatest(abs(x), abs(y), abs(z), abs(quality)) < 'Infinity') NOT VALID;
    END IF;
END $$;

-- El indice de la restriccion unica lo sustituye.
DROP INDEX IF EXISTS idx_positions_tag_ts;
COMMIT;

SELECT (SELECT count(*) FROM positions) AS positions,
       (SELECT count(*) FROM positions_archive) AS archived,
       (SELECT count(*) FROM positions
        WHERE NOT greatest(abs(x), abs(y), abs(z), abs(quality)) < 'Infinity') AS non_finite;
