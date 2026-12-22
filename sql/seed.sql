-- Solo se ejecuta al crear una base nueva, después de schema.sql.
-- Configuración inicial para 5 MaUWB: 4 anchors (A0-A3) + 1 tag (T0).
-- Local medido: aprox. 7.4 x 4.4 m. Eje X y eje Y en metros desde el origen
-- (0,0) elegido en el montaje. Todos los anchors a 0.8 m de altura; el tag
-- circula a 1.0 m (RTLS_TAG_HEIGHT).
INSERT INTO anchors (id, x, y, z, description) VALUES
    ('A0', 6.2,  2.2,  0.8, 'Pasarela USB (COM3)'),
    ('A1', 7.37, 4.4,  0.8, 'Anchor A1'),
    ('A2', 0.0,  4.4,  0.8, 'Anchor A2'),
    ('A3', 0.0,  0.67, 0.8, 'Anchor A3')
ON CONFLICT (id) DO NOTHING;

INSERT INTO tags (id, employee) VALUES ('T0', 'Tag de pruebas')
ON CONFLICT (id) DO NOTHING;
