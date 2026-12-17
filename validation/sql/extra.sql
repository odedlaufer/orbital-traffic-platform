-- Approaches we found that SOCRATES does not list, although it looks for such pairs: at least one
-- active satellite, and not two active ones of the same fleet.
WITH named AS (
    SELECT
        norad_id,
        coalesce(object_type = 'PAY' AND list_contains($active_codes, ops_status_code), false)
            AS active,
        regexp_extract(object_name, '^[A-Z]+(?:[ -][A-Z]+)*') AS fleet
    FROM satcat
)
SELECT
    c.primary_id,
    c.secondary_id,
    c.tca,
    c.miss_km,
    c.rel_speed_kms,
    CASE
        WHEN o1.reported IS NOT true OR o2.reported IS NOT true THEN 'object not in the report'
        WHEN NOT (o1.same_elements AND o2.same_elements) THEN 'other element sets'
        WHEN c.miss_km > $report_km - 0.1 THEN 'close to the 5 km limit'
        ELSE 'unexplained'
    END AS reason
FROM conjunctions AS c
INNER JOIN named AS n1 ON n1.norad_id = c.primary_id
INNER JOIN named AS n2 ON n2.norad_id = c.secondary_id
LEFT JOIN objects AS o1 ON o1.norad_id = c.primary_id
LEFT JOIN objects AS o2 ON o2.norad_id = c.secondary_id
WHERE c.miss_km <= $report_km
    AND c.rel_speed_kms > $co_orbiting_kms
    AND (n1.active OR n2.active)
    AND NOT (n1.active AND n2.active AND n1.fleet = n2.fleet)
    AND NOT EXISTS (
        SELECT 1 FROM events AS e
        WHERE least(e.norad_id_1, e.norad_id_2) = c.primary_id
            AND greatest(e.norad_id_1, e.norad_id_2) = c.secondary_id
            AND abs(date_diff('microsecond', e.tca, c.tca)) <= $tolerance_s * 1e6
    )
ORDER BY c.primary_id, c.secondary_id, c.tca
