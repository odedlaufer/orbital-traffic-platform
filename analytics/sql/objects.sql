-- One row per object in the latest catalog snapshot: derived orbit plus SATCAT metadata.
-- Objects that SATCAT already reports as decayed are left out.
SELECT
    e.norad_id,
    coalesce(s.object_name, e.object_name, '') AS object_name,
    coalesce(s.object_type, 'UNK') AS object_type,
    coalesce(s.owner, 'UNK') AS owner,
    year(s.launch_date)::BIGINT AS launch_year,
    e.regime,
    (e.perigee_km + e.apogee_km) / 2 AS mean_altitude_km,
    coalesce(s.object_type = 'PAY' AND list_contains($active_codes, s.ops_status_code), false)
        AS active_payload
FROM elements AS e
LEFT JOIN satcat AS s USING (norad_id)
WHERE s.decay_date IS NULL
ORDER BY e.norad_id
