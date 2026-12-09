-- Corrección controlada del kilometraje de SQY527
-- km válido confirmado: 190.082
-- Crea respaldo de la fila antes de modificarla.

CREATE TABLE IF NOT EXISTS vehiculos_bak_km_20261127 AS
SELECT * FROM vehiculos WHERE id = 4;

UPDATE vehiculos
SET
    km_actual = 190082,
    km_base_control = 190082,
    km_gps_inicial = km_gps
WHERE id = 4;
