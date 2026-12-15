-- LEO objects per 50 km band of mean altitude; band_km is the lower edge.
SELECT
    $day::DATE AS day,
    (floor(mean_altitude_km / 50) * 50)::BIGINT AS band_km,
    object_type,
    count(*) AS objects,
    count(*) FILTER (active_payload) AS active_payloads
FROM objects
WHERE regime = 'LEO' AND mean_altitude_km < 2000
GROUP BY band_km, object_type
ORDER BY band_km, object_type
