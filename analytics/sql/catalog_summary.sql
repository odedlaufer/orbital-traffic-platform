SELECT
    $day::DATE AS day,
    count(*) AS objects,
    count(*) FILTER (norad_id >= 100000) AS six_digit_objects,
    count(*) FILTER (object_type = 'PAY') AS payloads,
    count(*) FILTER (active_payload) AS active_payloads,
    count(*) FILTER (object_type = 'R/B') AS rocket_bodies,
    count(*) FILTER (object_type = 'DEB') AS debris,
    count(*) FILTER (object_type = 'UNK') AS unknown,
    count(*) FILTER (regime = 'LEO') AS leo_objects,
    (SELECT count(*) FROM satcat
     WHERE decay_date IS NULL AND coalesce(orbit_center, 'EA') = 'EA') AS satcat_in_orbit,
    $gp_snapshot::VARCHAR AS gp_snapshot,
    $satcat_snapshot::VARCHAR AS satcat_snapshot,
    $source_commit::VARCHAR AS source_commit,
    $model_version::VARCHAR AS model_version
FROM objects
