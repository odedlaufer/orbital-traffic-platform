-- Payloads and rocket bodies in Earth orbit at the end of each year, from SATCAT alone.
-- Debris is left out: SATCAT dates a fragment by the launch of its parent, so the debris of a
-- 2007 break-up would appear in the year the satellite was launched.
WITH years AS (
    SELECT
        y::BIGINT AS year,
        make_date(y::BIGINT, 1, 1) AS first_day,
        least(make_date(y::BIGINT, 12, 31), $day::DATE) AS last_day
    FROM range(1957, year($day::DATE) + 1) AS r (y)
),
launched AS (
    SELECT object_type, launch_date, decay_date
    FROM satcat
    WHERE object_type IN ('PAY', 'R/B')
        AND launch_date IS NOT NULL
        AND coalesce(orbit_center, 'EA') = 'EA'
)
SELECT
    y.year,
    l.object_type,
    count(*) FILTER (l.decay_date IS NULL OR l.decay_date > y.last_day) AS in_orbit,
    count(*) FILTER (l.launch_date >= y.first_day) AS launched,
    count(*) FILTER (l.decay_date BETWEEN y.first_day AND y.last_day) AS decayed
FROM years AS y
JOIN launched AS l ON l.launch_date <= y.last_day
GROUP BY y.year, l.object_type
ORDER BY y.year, l.object_type
