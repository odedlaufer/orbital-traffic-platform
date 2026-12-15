-- Large constellations, matched by the start of the SATCAT name.
-- keeps_station: the satellites steer to fixed places relative to each other. The screening
-- reports passes between two of them separately (ADR-0011).
SELECT prefix, constellation, keeps_station
FROM (
    VALUES
        ('STARLINK', 'Starlink', true),
        ('ONEWEB', 'OneWeb', true),
        ('QIANFAN', 'Qianfan', true),
        ('HULIANWANG', 'Guowang', true),
        ('KUIPER', 'Amazon Kuiper', true),
        ('IRIDIUM', 'Iridium', true),
        ('GLOBALSTAR', 'Globalstar', true),
        ('FLOCK', 'Planet Flock', false),
        ('LEMUR', 'Spire Lemur', false),
        ('JILIN', 'Jilin', false),
        ('YAOGAN', 'Yaogan', false),
        ('ICEYE', 'ICEYE', false)
) AS names (prefix, constellation, keeps_station)
