SELECT
    $day::DATE AS day,
    regime,
    object_type,
    owner,
    count(*) AS objects,
    count(*) FILTER (active_payload) AS active_payloads
FROM objects
GROUP BY regime, object_type, owner
ORDER BY objects DESC, regime, object_type, owner
