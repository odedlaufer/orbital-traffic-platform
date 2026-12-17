-- Each SOCRATES event with the nearest approach we found for the same pair within $tolerance_s
-- (VAL-2), and the reason if there is none.
WITH candidates AS (
    SELECT
        e.event,
        c.tca AS our_tca,
        c.miss_km AS our_miss_km,
        c.rel_speed_kms AS our_speed_kms,
        abs(date_diff('microsecond', e.tca, c.tca)) / 1e6 AS tca_difference_s
    FROM events AS e
    INNER JOIN conjunctions AS c
        ON c.primary_id = least(e.norad_id_1, e.norad_id_2)
        AND c.secondary_id = greatest(e.norad_id_1, e.norad_id_2)
        AND abs(date_diff('microsecond', e.tca, c.tca)) <= $tolerance_s * 1e6
),
nearest AS (
    SELECT * FROM candidates
    QUALIFY row_number() OVER (PARTITION BY event ORDER BY tca_difference_s) = 1
)
SELECT
    e.event,
    e.norad_id_1,
    e.norad_id_2,
    e.tca,
    e.range_km,
    e.speed_kms,
    e.max_probability,
    o1.same_elements AND o2.same_elements AS same_elements,
    n.our_tca,
    n.our_miss_km,
    n.tca_difference_s,
    CASE
        WHEN o1.norad_id IS NULL OR o2.norad_id IS NULL THEN 'object not in our catalog'
        WHEN NOT (o1.in_scope AND o2.in_scope) THEN 'object not screened'
        WHEN n.event IS NULL THEN 'missed'
        WHEN n.our_miss_km > $report_km THEN 'found beyond 5 km'
        ELSE 'found'
    END AS outcome
FROM events AS e
LEFT JOIN objects AS o1 ON o1.norad_id = e.norad_id_1
LEFT JOIN objects AS o2 ON o2.norad_id = e.norad_id_2
LEFT JOIN nearest AS n USING (event)
ORDER BY e.event
