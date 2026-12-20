"""The API with a lake and a QuestDB in memory (FR-API1, FR-API2, ADR-0015)."""

from __future__ import annotations

import json
import warnings
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from fastapi import FastAPI
from sgp4.api import jday

from alerts.check import Alert as AlertRule
from alerts.check import AlertLog
from alerts.check import save as save_alerts
from alerts.check import update as update_alerts
from analytics.population import Inputs
from api.app import COMMIT_HEADER, create_app
from api.globe import CESIUM_URL, add_globe
from api.openapi import SNAPSHOT, description, render
from api.positions import TIMESCALE
from api.state import Approaches, LakeState, NotInLakeError, Population
from screening.engine import CONJUNCTION_SCHEMA, Catalog
from tests.test_history import obj, satcat
from tests.test_screening import START, elements, record

with warnings.catch_warnings():  # Starlette asks for httpx2 in its test client; httpx still works
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

ISS = record(25544, OBJECT_NAME="ISS (ZARYA)", MEAN_MOTION=15.5, INCLINATION=51.6)
SSO = record(43013, OBJECT_NAME="NOAA 20", MEAN_MOTION=14.2, INCLINATION=98.7)
GEO = record(41866, OBJECT_NAME="GOES 16", MEAN_MOTION=1.0027, INCLINATION=0.05)
FALLING = record(99001, OBJECT_NAME="FALLING", MEAN_MOTION=16.3, BSTAR=0.3, ECCENTRICITY=0.001)
SATCAT = satcat(
    obj(25544, "ISS (ZARYA)", owner="ISS", rcs_m2=399.05),
    obj(43013, "NOAA 20", owner="US"),
    obj(41866, "GOES 16", owner="US"),
    obj(99001, "FALLING"),
    obj(5, "VANGUARD 1 DEB", object_type="DEB", ops_status_code=None),
    obj(11, "GONE", decay_date=date(2026, 12, 1)),
)


def approach(
    one: int, other: int, hours: float, miss: float, kind: str, constellation: str | None = None
) -> dict[str, Any]:
    return {
        "primary_id": one,
        "secondary_id": other,
        "tca": START + timedelta(hours=hours),
        "miss_km": miss,
        "rel_speed_kms": 10.0,
        "primary_age_h": 2.0,
        "secondary_age_h": 3.0,
        "pair_kind": kind,
        "constellation": constellation,
        "run_id": "screen-20261215T090000Z",
    }


APPROACHES = pa.Table.from_pylist(
    [  # not in time order, as in the lake
        approach(25544, 43013, 30.0, 4.0, "other active / other active"),
        approach(5, 25544, 2.0, 0.5, "other active / uncontrolled"),
        approach(43013, 41866, 10.0, 1.5, "other active / other active"),
        approach(5, 43013, 50.0, 4.9, "other active / uncontrolled"),
        approach(25544, 41866, 20.0, 0.2, "within Starlink", "Starlink"),
    ],
    schema=pa.schema(
        [
            *CONJUNCTION_SCHEMA,
            pa.field("pair_kind", pa.string()),
            pa.field("constellation", pa.string()),
            pa.field("run_id", pa.string()),
        ]
    ),
)
POPULATION = Population(
    day=date(2026, 12, 15),
    summary={
        "objects": 4,
        "payloads": 3,
        "active_payloads": 3,
        "rocket_bodies": 0,
        "debris": 1,
        "unknown": 0,
        "six_digit_objects": 0,
        "satcat_in_orbit": 5,
        "gp_snapshot": "20261215T080000Z",
    },
    breakdown=[
        {"regime": "LEO", "object_type": "PAY", "objects": 2, "active_payloads": 2},
        {"regime": "GEO", "object_type": "PAY", "objects": 1, "active_payloads": 1},
    ],
)


def lake_state(commit_id: str = "c1", *, screened: bool = True) -> LakeState:
    inputs = Inputs(
        commit_id=commit_id,
        gp_snapshot="20261215T080000Z",
        satcat_snapshot="20261215T080000Z",
        elements=elements(ISS, SSO, GEO, FALLING),
        satcat=SATCAT,
    )
    found = Approaches.from_table("20261215T080000Z", APPROACHES) if screened else None
    return LakeState(commit_id, inputs, found, POPULATION, START)


class FakeLake:
    def __init__(self, *states: LakeState | Exception) -> None:
        self.states = list(states)
        self.loads = 0

    def head(self) -> str:
        current = self.states[0]
        if isinstance(current, Exception):
            raise current
        return current.commit_id

    def load(self, commit_id: str) -> LakeState:
        self.loads += 1
        current = self.states[0]
        assert isinstance(current, LakeState)
        return current


class FakeStore:
    """Answers the API's queries like QuestDB; `down` makes it unreachable."""

    def __init__(
        self, tables: dict[str, list[dict[str, Any]]] | None = None, *, down: bool = False
    ) -> None:
        self.tables, self.down = tables or {}, down

    def table(self, name: str) -> str:
        return name

    def query(self, sql: str, *, timeout: float = 30.0) -> list[dict[str, Any]]:
        if self.down:
            raise httpx.ConnectError("Connection refused")
        name = sql.split(" FROM ", 1)[1].split(maxsplit=1)[0]
        rows = [r for r in self.tables.get(name, []) if "WHERE active" not in sql or r["active"]]
        rows = sorted(rows, key=lambda r: r["ts"], reverse=True)
        return rows[: int(sql.rsplit("LIMIT ", 1)[1])]


WEATHER: dict[str, list[dict[str, Any]]] = {
    "solar_wind_plasma": [
        {"ts": "2026-12-15T07:58:00.000000Z", "source": "SOLAR1", "speed": 420.0,
         "density": 5.1, "temperature": 90000.0, "active": True},
        {"ts": "2026-12-15T07:59:00.000000Z", "source": "ACE", "speed": 999.0,
         "density": 1.0, "temperature": 1.0, "active": False},
    ],
    "solar_wind_mag": [
        {"ts": "2026-12-15T07:58:00.000000Z", "source": "SOLAR1", "bt": 6.2, "bz_gsm": -3.1,
         "active": True},
    ],
    "kp_index": [{"ts": "2026-12-15T06:00:00.000000Z", "kp": 5.33}],
    "sw_alerts": [
        {"ts": "2026-12-15T05:00:00.000000Z", "message": "Space Weather Message Code: ALTK05\n"
         "ALERT: Geomagnetic K-index of 5\nIssue Time: 2026 Dec 15"},
    ],
}  # fmt: skip


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = create_app(lambda: FakeLake(lake_state()), lambda: FakeStore(WEATHER), refresh_s=None)  # type: ignore[arg-type,return-value]
    with TestClient(app) as test_client:
        yield test_client


def get(client: TestClient, url: str, status: int = 200) -> Any:
    response = client.get(url)
    assert response.status_code == status, response.text
    return response.json()


# ---------------------------------------------------------------- objects


def test_object_with_satcat_and_elements(client: TestClient) -> None:
    response = client.get("/objects/25544")

    assert response.headers[COMMIT_HEADER] == "c1"
    body = response.json()
    assert (body["name"], body["object_type"], body["owner"]) == ("ISS (ZARYA)", "PAY", "ISS")
    assert body["elements"]["mean_motion"] == 15.5
    assert body["elements"]["regime"] == "LEO"
    assert body["elements"]["epoch"] == "2026-12-15T06:00:00Z"


def test_object_that_is_only_in_satcat(client: TestClient) -> None:
    body = get(client, "/objects/11")

    assert (body["name"], body["decay_date"], body["elements"]) == ("GONE", "2026-12-01", None)


def test_unknown_object(client: TestClient) -> None:
    assert "neither in SATCAT" in get(client, "/objects/777", 404)["detail"]
    get(client, "/objects/0", 422)


# ---------------------------------------------------------------- positions


def own_geodetic(position_km: list[float], when: datetime) -> tuple[float, float, float]:
    """TEME to latitude, longitude, height without Skyfield: GMST 1982 and WGS84."""
    ut1 = TIMESCALE.from_datetime(when).ut1
    t = (ut1 - 2451545.0) / 36525.0
    gmst = (67310.54841 + (876600 * 3600 + 8640184.812866) * t + 0.093104 * t**2) % 86400
    theta = np.radians(gmst / 240.0)
    x, y, z = position_km
    x, y = np.cos(theta) * x + np.sin(theta) * y, -np.sin(theta) * x + np.cos(theta) * y
    a, f = 6378.137, 1 / 298.257223563
    e2, p = f * (2 - f), float(np.hypot(x, y))
    latitude = float(np.arctan2(z, p * (1 - e2)))
    for _ in range(10):
        n = a / np.sqrt(1 - e2 * np.sin(latitude) ** 2)
        height = p / np.cos(latitude) - n
        latitude = float(np.arctan2(z, p * (1 - e2 * n / (n + height))))
    return float(np.degrees(latitude)), float(np.degrees(np.arctan2(y, x))), float(height)


@pytest.mark.parametrize("norad_id", [25544, 43013, 41866])
def test_position_agrees_with_an_independent_conversion(client: TestClient, norad_id: int) -> None:
    when = START + timedelta(hours=7, minutes=13)
    response = client.get(f"/objects/{norad_id}/position", params={"t": when.isoformat()})
    body = response.json()

    table = lake_state().inputs.elements
    one = table.filter(pc.equal(table.column("norad_id"), pa.scalar(norad_id)))
    [satellite] = Catalog.from_table(one).satellites()
    _, r, v = satellite.sgp4(*jday(*when.timetuple()[:5], when.second))
    assert [body["position_km"][k] for k in "xyz"] == pytest.approx(r, abs=1e-6)
    assert body["speed_kms"] == pytest.approx(float(np.linalg.norm(v)))
    latitude, longitude, height = own_geodetic(r, when)
    ground_m = np.radians(
        np.hypot(body["latitude_deg"] - latitude, (body["longitude_deg"] - longitude)
                 * np.cos(np.radians(latitude)))
    ) * 6_371_000  # fmt: skip
    assert ground_m < 1.0
    assert body["height_km"] == pytest.approx(height, abs=1e-3)


def test_time_without_a_zone_is_utc(client: TestClient) -> None:
    naive = get(client, "/objects/25544/position?t=2026-12-15T09:00:00")
    aware = client.get("/objects/25544/position", params={"t": "2026-12-15T11:00:00+02:00"}).json()

    assert naive == aware
    assert naive["t"] == "2026-12-15T09:00:00Z"


def test_no_position_far_from_the_epoch(client: TestClient) -> None:
    detail = get(client, "/objects/25544/position?t=2027-01-01T00:00:00Z", 422)["detail"]

    assert "more than 14 days from the epoch" in detail


def test_no_position_after_coming_down(client: TestClient) -> None:
    detail = get(client, "/objects/99001/position?t=2026-12-16T06:00:00Z", 422)["detail"]

    assert detail == "the object came down by 2026-12-15 07:00 UTC"


def test_no_position_for_an_object_without_elements(client: TestClient) -> None:
    get(client, "/objects/11/position", 404)


# ---------------------------------------------------------------- conjunctions


def test_approaches_in_time_order_without_constellations(client: TestClient) -> None:
    body = get(client, "/conjunctions")

    assert (body["catalog"], body["run_id"]) == ("20261215T080000Z", "screen-20261215T090000Z")
    assert body["total"] == 4
    assert [a["tca"][11:13] for a in body["approaches"]] == ["10", "18", "14", "10"]
    assert [a["miss_km"] for a in body["approaches"]] == [0.5, 1.5, 4.0, 4.9]
    first = body["approaches"][0]
    assert (first["primary_name"], first["secondary_name"]) == ("VANGUARD 1 DEB", "ISS (ZARYA)")


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("from=2026-12-15T12:00:00Z&to=2026-12-16T15:00:00", [1.5, 4.0]),
        ("max_km=1.5", [0.5, 1.5]),
        ("object=43013", [1.5, 4.0, 4.9]),
        ("kind=other active / uncontrolled", [0.5, 4.9]),
        ("kind=within Starlink", [0.2]),
        ("constellations=true", [0.5, 1.5, 0.2, 4.0, 4.9]),
        ("limit=2", [0.5, 1.5]),
    ],
)
def test_approaches_filtered(client: TestClient, query: str, expected: list[float]) -> None:
    body = get(client, f"/conjunctions?{query}")

    assert [a["miss_km"] for a in body["approaches"]] == expected
    if query == "limit=2":
        assert body["total"] == 4


@pytest.mark.parametrize("query", ["max_km=5.1", "max_km=0", "limit=0", "limit=1001", "object=0"])
def test_approaches_with_bad_limits(client: TestClient, query: str) -> None:
    get(client, f"/conjunctions?{query}", 422)


def test_no_screening_yet() -> None:
    app = create_app(lambda: FakeLake(lake_state(screened=False)), FakeStore, refresh_s=None)  # type: ignore[arg-type]
    with TestClient(app) as client:
        assert get(client, "/conjunctions", 503)["detail"] == "no screening in the lake yet"
        assert get(client, "/health")["screening_catalog"] is None


def test_globe_catalog_as_columns(client: TestClient) -> None:
    response = client.get("/globe/catalog")

    assert response.headers[COMMIT_HEADER] == "c1"
    body = response.json()
    assert (body["commit"], body["catalog"]) == ("c1", "20261215T080000Z")
    columns = {k: v for k, v in body.items() if isinstance(v, list)}
    assert {len(v) for v in columns.values()} == {4}
    rows = {n: i for i, n in enumerate(body["norad_id"])}
    assert body["object_type"][rows[25544]] == "PAY"
    assert body["epoch_unix_s"][rows[25544]] == START.timestamp() - 2 * 3600
    assert body["down_unix_s"][rows[25544]] is None
    assert body["down_unix_s"][rows[99001]] == datetime(2026, 12, 15, 7, tzinfo=UTC).timestamp()
    assert 0 < body["ut1_minus_utc_s"] < 0.9


def app_with_alerts(log_path: Path) -> FastAPI:
    return create_app(
        lambda: FakeLake(lake_state()),
        lambda: FakeStore(WEATHER),  # type: ignore[arg-type,return-value]
        refresh_s=None,
        alerts_log=log_path,
    )


def test_alerts_open_and_of_the_last_day(tmp_path: Path) -> None:
    log_path = tmp_path / "alerts.json"
    now = datetime.now(UTC).replace(microsecond=0)
    gap = AlertRule("Space weather gap", "solar wind", "newest row 12 min ago")
    storm = AlertRule("Storm", "Kp", "Kp 5.00")
    log, _ = update_alerts(AlertLog(), [storm], now - timedelta(hours=30))
    log, _ = update_alerts(log, [gap], now - timedelta(minutes=5))
    save_alerts(log, log_path)

    with TestClient(app_with_alerts(log_path)) as local:
        alerts = get(local, "/alerts")
    with TestClient(app_with_alerts(tmp_path / "none.json")) as empty:
        nothing = get(empty, "/alerts")

    since = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    assert alerts["open"] == [
        {"name": gap.name, "subject": gap.subject, "detail": gap.detail, "since": since}
    ]
    assert [(c["change"], c["name"]) for c in alerts["changes"]] == [
        ("opened", "Space weather gap"),  # one run records its openings before its clearings
        ("cleared", "Storm"),
    ]
    assert nothing == {"checked_at": None, "open": [], "changes": []}


def test_globe_page_loads_cesium_from_the_cdn_and_the_page_files(client: TestClient) -> None:
    page = client.get("/globe")

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "__CESIUM__" not in page.text
    assert f'<script src="{CESIUM_URL}Cesium.js">' in page.text
    assert '<script type="module" src="/globe/static/globe.js">' in page.text
    script = client.get("/globe/static/globe.js")
    assert script.status_code == 200
    assert 'from "/globe/static/pkg/propagate.js"' in script.text
    assert client.get("/globe/static/globe.css").status_code == 200
    assert client.get("/globe/static/missing.js").status_code == 404


def test_globe_page_with_another_cesium_url(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text('<script src="__CESIUM__Cesium.js"></script>')
    app = FastAPI()
    add_globe(app, web=tmp_path, cesium_url="http://127.0.0.1:9999/Cesium/")

    with TestClient(app) as local:
        assert (
            local.get("/globe").text
            == '<script src="http://127.0.0.1:9999/Cesium/Cesium.js"></script>'
        )
    with pytest.raises(ValueError, match="must end with"):
        add_globe(FastAPI(), web=tmp_path, cesium_url="http://127.0.0.1:9999/Cesium")


# ---------------------------------------------------------------- population and weather


def test_population(client: TestClient) -> None:
    body = get(client, "/population")

    assert (body["day"], body["catalog"], body["objects"], body["debris"]) == (
        "2026-12-15", "20261215T080000Z", 4, 1
    )  # fmt: skip
    assert body["by_regime_and_type"][0] == {
        "regime": "LEO", "object_type": "PAY", "objects": 2, "active_payloads": 2
    }  # fmt: skip


def test_latest_space_weather(client: TestClient) -> None:
    body = get(client, "/space-weather/latest")

    assert (body["solar_wind"]["source"], body["solar_wind"]["speed"]) == ("SOLAR1", 420.0)
    assert body["magnetic_field"]["bz_gsm"] == -3.1
    assert (body["kp"]["kp"], body["kp"]["storm_level"]) == (5.33, "G1 storm")
    assert body["alerts"] == [
        {"ts": "2026-12-15T05:00:00Z", "headline": "ALERT: Geomagnetic K-index of 5"}
    ]


def test_space_weather_before_the_first_row() -> None:
    app = create_app(lambda: FakeLake(lake_state()), lambda: FakeStore({}), refresh_s=None)  # type: ignore[arg-type,return-value]
    with TestClient(app) as client:
        body = get(client, "/space-weather/latest")
    assert body == {"solar_wind": None, "magnetic_field": None, "kp": None, "alerts": []}


def test_space_weather_when_questdb_is_down() -> None:
    down = FakeStore(WEATHER, down=True)
    app = create_app(lambda: FakeLake(lake_state()), lambda: down, refresh_s=None)  # type: ignore[arg-type,return-value]
    with TestClient(app) as client:
        assert get(client, "/space-weather/latest", 503)["detail"].startswith("QuestDB: ")


# ---------------------------------------------------------------- serving


def test_nothing_served_before_the_first_catalog() -> None:
    lake = FakeLake(
        NotInLakeError("main needs a merged Space-Track catalog and a merged SATCAT first")
    )
    app = create_app(lambda: lake, FakeStore, refresh_s=None)  # type: ignore[arg-type]
    with TestClient(app) as client:
        health = get(client, "/health")
        detail = get(client, "/objects/25544", 503)["detail"]

    assert (health["serving"], health["objects"]) == (False, 0)
    assert detail == health["problem"]
    assert "needs a merged" in detail


def test_new_commit_is_loaded_and_a_failure_keeps_the_old_one() -> None:
    lake = FakeLake(lake_state("c1"))
    app = create_app(lambda: lake, FakeStore, refresh_s=None)  # type: ignore[arg-type]
    with TestClient(app) as client:
        served = client.app.state.served  # type: ignore[attr-defined]
        served.refresh()
        assert lake.loads == 1  # same commit: not loaded again

        lake.states = [lake_state("c2")]
        served.refresh()
        assert client.get("/objects/25544").headers[COMMIT_HEADER] == "c2"

        lake.states = [ConnectionError("lakeFS is down")]
        served.refresh()
        assert client.get("/objects/25544").headers[COMMIT_HEADER] == "c2"
        assert get(client, "/health")["problem"] == "lakeFS: lakeFS is down"
    assert lake.loads == 2


def test_openapi_description_is_unchanged() -> None:
    """The contract (PRD 8.3). After a deliberate change: `make api-openapi`."""
    assert render(description()) == SNAPSHOT.read_text()
    assert json.loads(SNAPSHOT.read_text())["info"]["title"] == "Orbital Traffic API"


def test_element_epochs_carry_utc() -> None:
    """Element epochs in the lake carry UTC; positions must not mix aware and naive times."""
    epoch = lake_state().elements(25544)
    assert epoch is not None
    assert epoch["epoch"].tzinfo is not None
    assert epoch["epoch"] == datetime(2026, 12, 15, 6, tzinfo=UTC)
