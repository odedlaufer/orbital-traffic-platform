-- Each approach with the kind of its two objects, and the constellation if both keep station in it.
-- "uncontrolled": debris, rocket bodies, unidentified objects and satellites that no longer work.
WITH objects AS (
    SELECT
        s.norad_id,
        coalesce(
            s.object_type = 'PAY' AND list_contains($active_codes, s.ops_status_code), false
        ) AS active,
        CASE WHEN active AND n.keeps_station THEN n.constellation END AS constellation,
        CASE
            WHEN NOT active THEN 'uncontrolled'
            WHEN n.constellation = 'Starlink' THEN 'Starlink'
            ELSE 'other active'
        END AS kind
    FROM satcat AS s
    LEFT JOIN constellation_names AS n ON starts_with(s.object_name, n.prefix)
),
labelled AS (
    SELECT
        c.*,
        CASE WHEN p.constellation = s.constellation THEN p.constellation END AS constellation,
        coalesce(p.kind, 'uncontrolled') AS one,
        coalesce(s.kind, 'uncontrolled') AS other
    FROM conjunctions AS c
    LEFT JOIN objects AS p ON p.norad_id = c.primary_id
    LEFT JOIN objects AS s ON s.norad_id = c.secondary_id
)
SELECT
    * EXCLUDE (one, other, constellation),
    coalesce(
        'within ' || constellation,
        least(one, other) || ' / ' || greatest(one, other)
    ) AS pair_kind,
    constellation
FROM labelled
ORDER BY primary_id, secondary_id, tca
