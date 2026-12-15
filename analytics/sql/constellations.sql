-- Large constellations, matched by the start of the SATCAT name.
WITH prefixes (prefix, constellation) AS (
    VALUES
        ('STARLINK', 'Starlink'),
        ('ONEWEB', 'OneWeb'),
        ('QIANFAN', 'Qianfan'),
        ('HULIANWANG', 'Guowang'),
        ('KUIPER', 'Amazon Kuiper'),
        ('FLOCK', 'Planet Flock'),
        ('LEMUR', 'Spire Lemur'),
        ('IRIDIUM', 'Iridium'),
        ('GLOBALSTAR', 'Globalstar'),
        ('JILIN', 'Jilin'),
        ('YAOGAN', 'Yaogan'),
        ('ICEYE', 'ICEYE')
),
payloads AS (
    SELECT coalesce(p.constellation, 'Other') AS constellation, o.active_payload
    FROM objects AS o
    LEFT JOIN prefixes AS p ON starts_with(o.object_name, p.prefix)
    WHERE o.object_type = 'PAY'
)
SELECT
    $day::DATE AS day,
    constellation,
    count(*) AS payloads,
    count(*) FILTER (active_payload) AS active_payloads,
    coalesce(
        count(*) FILTER (active_payload) / nullif(sum(count(*) FILTER (active_payload)) OVER (), 0),
        0
    )::DOUBLE AS share_of_active
FROM payloads
GROUP BY constellation
ORDER BY active_payloads DESC, constellation
