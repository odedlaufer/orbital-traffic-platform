-- Passes per 12 hours of look-ahead and kind of pair. Objects flying together are left out.
-- "debris" here means anything that cannot manoeuvre: debris, rocket bodies, unidentified objects.
WITH kinds AS (
    SELECT
        norad_id,
        CASE
            WHEN object_type <> 'PAY' THEN 'debris'
            WHEN starts_with(coalesce(object_name, ''), 'STARLINK') THEN 'Starlink'
            ELSE 'other satellite'
        END AS kind
    FROM satcat
),
passes AS (
    SELECT
        (floor(date_diff('second', $start::TIMESTAMPTZ, c.tca) / 43200) * 12)::BIGINT AS from_hour,
        coalesce(p.kind, 'debris') AS one,
        coalesce(s.kind, 'debris') AS other,
        c.miss_km
    FROM conjunctions AS c
    LEFT JOIN kinds AS p ON p.norad_id = c.primary_id
    LEFT JOIN kinds AS s ON s.norad_id = c.secondary_id
    WHERE c.rel_speed_kms > $co_orbiting_kms
)
SELECT
    $run_id::VARCHAR AS run_id,
    from_hour,
    greatest(one, other) || ' / ' || least(one, other) AS pair_kind,
    count(*) AS passes,
    count(*) FILTER (miss_km < 1) AS passes_within_1km
FROM passes
GROUP BY from_hour, pair_kind
ORDER BY from_hour, pair_kind
