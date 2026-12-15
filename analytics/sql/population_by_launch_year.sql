-- For debris this is the launch year of the parent object, not the year of the break-up.
SELECT
    $day::DATE AS day,
    launch_year,
    object_type,
    count(*) AS objects
FROM objects
WHERE launch_year IS NOT NULL
GROUP BY launch_year, object_type
ORDER BY launch_year, object_type
