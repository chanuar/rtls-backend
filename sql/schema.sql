-- ranges es la fuente de verdad (datos crudos, nunca se borran por lógica de negocio)
-- positions es derivado y recalculable
-- El motor lo ejecuta en cada arranque: solo crea lo que falta y no cambia datos ni tablas existentes.
-- Una tabla positions anterior a las reglas de unicidad necesita check_positions.sql y migrate_positions.sql

CREATE TABLE IF NOT EXISTS anchors (
    id          TEXT PRIMARY KEY,
    x           DOUBLE PRECISION NOT NULL, -- metros, medido con cinta métrica
    y           DOUBLE PRECISION NOT NULL,
    z           DOUBLE PRECISION NOT NULL DEFAULT 0,
    description TEXT
);

CREATE TABLE IF NOT EXISTS tags (
    id          TEXT PRIMARY KEY,
    employee    TEXT,
    active      BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS ranges (
    id        BIGSERIAL PRIMARY KEY,
    tag_id    TEXT NOT NULL,
    anchor_id TEXT NOT NULL REFERENCES anchors(id),
    ts        TIMESTAMPTZ NOT NULL,
    distance  DOUBLE PRECISION NOT NULL,   -- metros
    rssi      DOUBLE PRECISION,
    raw       JSONB                        -- mensaje íntegro, solo en la primera fila de cada ronda (tag_id, ts)
);
CREATE INDEX IF NOT EXISTS idx_ranges_tag_ts ON ranges (tag_id, ts DESC);

CREATE TABLE IF NOT EXISTS positions (
    id       BIGSERIAL PRIMARY KEY,
    tag_id   TEXT NOT NULL,
    ts       TIMESTAMPTZ NOT NULL,
    x        DOUBLE PRECISION NOT NULL,
    y        DOUBLE PRECISION NOT NULL,
    z        DOUBLE PRECISION NOT NULL DEFAULT 0,
    quality  DOUBLE PRECISION,             -- residuo del ajuste (menor = mejor)
    n_anchors SMALLINT,
    CONSTRAINT positions_tag_ts_key UNIQUE (tag_id, ts),
    -- descarta NaN e infinitos: NaN es mayor que Infinity en PostgreSQL
    CONSTRAINT positions_finite CHECK (greatest(abs(x), abs(y), abs(z), abs(quality)) < 'Infinity')
);

-- Historial de calibraciones. La última fila es la vigente y coincide con la tabla anchors.
CREATE TABLE IF NOT EXISTS calibrations (
    id            SERIAL PRIMARY KEY,
    applied_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    tag_height    DOUBLE PRECISION NOT NULL CHECK (abs(tag_height) < 'Infinity'), -- metros
    anchors       JSONB NOT NULL,          -- {"A0": [x, y, z], ...} en metros
    note          TEXT,
    restored_from INTEGER REFERENCES calibrations(id)
);

-- Resultado de cada ronda procesada, aceptada o no. Las distancias están en ranges con el mismo (tag_id, ts).
CREATE TABLE IF NOT EXISTS cycles (
    tag_id         TEXT NOT NULL,
    ts             TIMESTAMPTZ NOT NULL,
    cycle          TEXT,                   -- NULL en el formato de un rango por mensaje
    source         TEXT,                   -- emisor declarado en el mensaje: gateway, simulator...
    calibration_id INTEGER REFERENCES calibrations(id),
    outcome        TEXT NOT NULL,          -- accepted o el motivo del rechazo
    raw_x          DOUBLE PRECISION,       -- solución de la ronda, antes del filtro
    raw_y          DOUBLE PRECISION,
    rms            DOUBLE PRECISION,
    x              DOUBLE PRECISION,       -- posición filtrada, solo si se aceptó
    y              DOUBLE PRECISION,
    PRIMARY KEY (tag_id, ts),
    CONSTRAINT cycles_finite CHECK (greatest(abs(raw_x), abs(raw_y), abs(rms), abs(x), abs(y)) < 'Infinity')
);

-- Cada fila es un plano completo de zonas; la última es la vigente.
CREATE TABLE IF NOT EXISTS zone_layouts (
    id             SERIAL PRIMARY KEY,
    applied_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    calibration_id INTEGER REFERENCES calibrations(id),
    zones          JSONB NOT NULL          -- [{"id", "name", "x", "y", "w", "h"}, ...] en metros
);

-- Tramos delimitados para medir precisión o comparar ajustes. Sin punto conocido, es un recorrido.
CREATE TABLE IF NOT EXISTS sessions (
    id             SERIAL PRIMARY KEY,
    label          TEXT NOT NULL,
    tag_id         TEXT NOT NULL,
    started_at     TIMESTAMPTZ NOT NULL,
    ended_at       TIMESTAMPTZ NOT NULL,
    truth_x        DOUBLE PRECISION,       -- punto medido con cinta, en metros
    truth_y        DOUBLE PRECISION,
    tag_height     DOUBLE PRECISION,       -- altura real del tag durante la prueba
    calibration_id INTEGER REFERENCES calibrations(id),
    settings       JSONB,                  -- ajustes del motor al crearla
    CHECK (ended_at > started_at),
    CHECK ((truth_x IS NULL) = (truth_y IS NULL)),
    CHECK (greatest(abs(truth_x), abs(truth_y), abs(tag_height)) < 'Infinity')
);
