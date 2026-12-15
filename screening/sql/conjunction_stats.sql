-- Passes per 12 hours of look-ahead and kind of pair. Objects flying together are left out.
SELECT
    $run_id::VARCHAR AS run_id,
    (floor(date_diff('second', $start::TIMESTAMPTZ, tca) / 43200) * 12)::BIGINT AS from_hour,
    pair_kind,
    count(*) AS passes,
    count(*) FILTER (miss_km < 1) AS passes_within_1km
FROM conjunctions
WHERE rel_speed_kms > $co_orbiting_kms
GROUP BY from_hour, pair_kind
ORDER BY from_hour, pair_kind
