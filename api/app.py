"""The API (FR-API1, FR-API2): objects, positions, close approaches, population, space weather.

Run with `uvicorn api.app:app`. Everything but the space weather comes from one lakeFS commit held
in memory, replaced in the background when `main` moves (ADR-0015).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path as FilePath
from typing import Annotated, Protocol

import anyio
import httpx
import lakefs
from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field

from alerts.check import LOG_PATH as ALERTS_LOG
from alerts.check import load as load_alerts
from api.globe import add_globe
from api.positions import NoPositionError, position, speed
from api.spaceweather import latest
from api.state import LakeState, NotInLakeError, load_state
from ingest.lake import LakeSettings, ensure_repository, make_client
from spaceweather.store import Store

REFRESH_S = 60.0
MAX_LIMIT = 1_000
REPORT_KM = 5.0
COMMIT_HEADER = "X-Lake-Commit"
log = logging.getLogger("api")


class Lake(Protocol):
    def head(self) -> str: ...
    def load(self, commit_id: str) -> LakeState: ...


class LakeFS:
    """The `main` branch of the platform's repository."""

    def __init__(
        self, settings: LakeSettings | None = None, repo: lakefs.Repository | None = None
    ) -> None:
        self.settings = settings or LakeSettings()
        self.repo = repo or ensure_repository(make_client(self.settings), self.settings)

    def head(self) -> str:
        commit_id: str = self.repo.branch(self.settings.default_branch).head.get_commit().id
        return commit_id

    def load(self, commit_id: str) -> LakeState:
        return load_state(self.repo.ref(commit_id), commit_id, datetime.now(UTC))


class Served:
    """The state being served, and why there is none if so."""

    def __init__(self, lake: Lake) -> None:
        self.lake = lake
        self.state: LakeState | None = None
        self.problem: str | None = "not loaded yet"

    def refresh(self) -> None:
        """Load `main` if it moved. On failure the old state stays."""
        try:
            head = self.lake.head()
            if self.state is None or self.state.commit_id != head:
                self.state = self.lake.load(head)
            self.problem = None
        except NotInLakeError as exc:
            self.problem = str(exc)
        except Exception as exc:
            self.problem = f"lakeFS: {exc}"
            log.exception("refresh failed")


# ---------------------------------------------------------------- answers


class Elements(BaseModel):
    epoch: datetime
    source: str
    mean_motion: float = Field(description="revolutions per day")
    eccentricity: float
    inclination: float = Field(description="degrees")
    raan: float = Field(description="degrees")
    arg_perigee: float = Field(description="degrees")
    mean_anomaly: float = Field(description="degrees")
    bstar: float
    semi_major_axis_km: float
    perigee_km: float
    apogee_km: float
    period_min: float
    regime: str


class SpaceObject(BaseModel):
    norad_id: int
    name: str
    intl_designator: str | None
    object_type: str | None = Field(description="PAY, R/B, DEB or UNK (SATCAT)")
    ops_status_code: str | None
    owner: str | None
    launch_date: date | None
    decay_date: date | None
    rcs_m2: float | None
    elements: Elements | None = Field(description="null if not in the latest catalog")


class Vector(BaseModel):
    x: float
    y: float
    z: float


class ObjectPosition(BaseModel):
    norad_id: int
    t: datetime
    epoch: datetime = Field(description="epoch of the element set used")
    position_km: Vector = Field(description="TEME frame")
    velocity_kms: Vector = Field(description="TEME frame")
    speed_kms: float
    latitude_deg: float
    longitude_deg: float
    height_km: float = Field(description="above the WGS84 ellipsoid")


class Approach(BaseModel):
    primary_id: int
    primary_name: str
    secondary_id: int
    secondary_name: str
    tca: datetime = Field(description="time of closest approach")
    miss_km: float
    rel_speed_kms: float
    primary_age_h: float = Field(description="age of the element set at TCA")
    secondary_age_h: float
    pair_kind: str
    constellation: str | None


class Approaches(BaseModel):
    catalog: str = Field(description="the catalog snapshot that was screened")
    run_id: str
    total: int = Field(description="approaches that match, before the limit")
    approaches: list[Approach]


class Group(BaseModel):
    regime: str
    object_type: str
    objects: int
    active_payloads: int


class PopulationAnswer(BaseModel):
    day: date
    catalog: str
    objects: int
    payloads: int
    active_payloads: int
    rocket_bodies: int
    debris: int
    unknown: int
    six_digit_objects: int
    satcat_in_orbit: int
    by_regime_and_type: list[Group]


class SolarWind(BaseModel):
    ts: datetime
    source: str
    speed: float | None = Field(description="km/s")
    density: float | None = Field(description="protons per cm3")
    temperature: float | None = Field(description="K")


class MagneticField(BaseModel):
    ts: datetime
    source: str
    bt: float | None = Field(description="nT")
    bz_gsm: float | None = Field(description="nT")


class Kp(BaseModel):
    ts: datetime = Field(description="start of the 3 hours")
    kp: float
    storm_level: str


class Alert(BaseModel):
    ts: datetime
    headline: str


class OpenAlert(BaseModel):
    name: str = Field(examples=["Space weather gap"])
    subject: str = Field(examples=["solar wind"])
    detail: str
    since: datetime


class AlertChange(BaseModel):
    at: datetime
    name: str
    subject: str
    change: str = Field(examples=["opened", "cleared"])
    detail: str


class Alerts(BaseModel):
    checked_at: datetime | None = Field(description="When the checks last ran; null if never")
    open: list[OpenAlert]
    changes: list[AlertChange] = Field(description="Openings and clearings of the last 24 hours")


class SpaceWeather(BaseModel):
    solar_wind: SolarWind | None
    magnetic_field: MagneticField | None
    kp: Kp | None
    alerts: list[Alert]


class GlobeCatalog(BaseModel):
    """Columns of equal length, one entry per object of the latest catalog."""

    commit: str
    catalog: str
    ut1_minus_utc_s: float = Field(description="to turn sidereal time into Earth rotation")
    norad_id: list[int]
    object_type: list[str]
    epoch_unix_s: list[float]
    down_unix_s: list[float | None] = Field(description="when the object came down (ADR-0016)")
    mean_motion: list[float] = Field(description="revolutions per day")
    eccentricity: list[float]
    inclination: list[float] = Field(description="degrees")
    raan: list[float] = Field(description="degrees")
    arg_perigee: list[float] = Field(description="degrees")
    mean_anomaly: list[float] = Field(description="degrees")
    bstar: list[float]


class Health(BaseModel):
    serving: bool
    problem: str | None
    commit: str | None
    catalog: str | None
    screening_catalog: str | None
    objects: int
    loaded_at: datetime | None


# ---------------------------------------------------------------- app


def served_state(request: Request, response: Response) -> LakeState:
    served: Served = request.app.state.served
    if served.state is None:
        raise HTTPException(503, served.problem or "not loaded yet")
    response.headers[COMMIT_HEADER] = served.state.commit_id
    return served.state


Current = Annotated[LakeState, Depends(served_state)]
NoradId = Annotated[int, Path(ge=1, description="catalog number")]


def _utc(when: datetime | None) -> datetime | None:
    """In UTC; times without a zone are UTC."""
    if when is None:
        return None
    return when.astimezone(UTC) if when.tzinfo else when.replace(tzinfo=UTC)


def add_alerts(app: FastAPI, log_path: FilePath) -> None:
    @app.get("/alerts")
    def alerts() -> Alerts:
        """The platform's alerts (ADR-0017): open ones, and what opened or cleared in 24 h."""
        log = load_alerts(log_path)
        since = datetime.now(UTC) - timedelta(hours=24)
        return Alerts(
            checked_at=log.checked_at,
            open=[OpenAlert.model_validate(o.model_dump()) for o in log.open.values()],
            changes=[
                AlertChange.model_validate(e.model_dump()) for e in log.events if e.at >= since
            ],
        )


def create_app(
    lake: Callable[[], Lake] = LakeFS,
    store: Callable[[], Store] = Store,
    *,
    refresh_s: float | None = REFRESH_S,
    alerts_log: FilePath = ALERTS_LOG,
) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        served = Served(lake())
        app.state.served, app.state.store = served, store()
        await anyio.to_thread.run_sync(served.refresh)
        task = asyncio.create_task(_keep_fresh(served, refresh_s)) if refresh_s else None
        yield
        if task:
            task.cancel()

    app = FastAPI(
        title="Orbital Traffic API",
        version="1.0.0",
        summary="Objects, positions and close approaches from public orbit data",
        lifespan=lifespan,
    )
    app.add_middleware(GZipMiddleware, minimum_size=1000)

    @app.get("/health")
    def health(request: Request) -> Health:
        served: Served = request.app.state.served
        current = served.state
        return Health(
            serving=current is not None,
            problem=served.problem,
            commit=current.commit_id if current else None,
            catalog=current.inputs.gp_snapshot if current else None,
            screening_catalog=current.approaches.catalog
            if current and current.approaches
            else None,
            objects=current.objects if current else 0,
            loaded_at=current.loaded_at if current else None,
        )

    @app.get("/objects/{norad_id}", responses={404: {"description": "unknown object"}})
    def space_object(norad_id: NoradId, current: Current) -> SpaceObject:
        known, elements = current.satcat(norad_id), current.elements(norad_id)
        if known is None and elements is None:
            raise HTTPException(404, f"object {norad_id} is neither in SATCAT nor in the catalog")
        meta = known or {}
        return SpaceObject(
            norad_id=norad_id,
            name=current.name(norad_id),
            intl_designator=meta.get("intl_designator") or (elements or {}).get("intl_designator"),
            object_type=meta.get("object_type"),
            ops_status_code=meta.get("ops_status_code"),
            owner=meta.get("owner"),
            launch_date=meta.get("launch_date"),
            decay_date=meta.get("decay_date"),
            rcs_m2=meta.get("rcs_m2"),
            elements=Elements.model_validate(elements) if elements else None,
        )

    @app.get(
        "/objects/{norad_id}/position",
        responses={
            404: {"description": "not in the latest catalog"},
            422: {"description": "no meaningful position at that time"},
        },
    )
    def object_position(
        norad_id: NoradId,
        current: Current,
        t: Annotated[datetime | None, Query(description="UTC if no zone; default now")] = None,
    ) -> ObjectPosition:
        when = _utc(t) or datetime.now(UTC)
        satellite, elements = current.satellite(norad_id), current.elements(norad_id)
        if satellite is None or elements is None:
            raise HTTPException(404, f"object {norad_id} is not in the latest catalog")
        try:
            where = position(satellite, elements["epoch"], when, current.down(norad_id))
        except NoPositionError as exc:
            raise HTTPException(422, str(exc)) from exc
        return ObjectPosition(
            norad_id=norad_id,
            t=when,
            epoch=elements["epoch"],
            position_km=Vector(**dict(zip("xyz", where.position_km, strict=True))),
            velocity_kms=Vector(**dict(zip("xyz", where.velocity_kms, strict=True))),
            speed_kms=speed(where.velocity_kms),
            latitude_deg=where.latitude_deg,
            longitude_deg=where.longitude_deg,
            height_km=where.height_km,
        )

    @app.get("/conjunctions", responses={503: {"description": "no screening in the lake yet"}})
    def conjunctions(  # noqa: PLR0913, PLR0917 - query parameters
        current: Current,
        start: Annotated[
            datetime | None, Query(alias="from", description="TCA from, UTC if no zone")
        ] = None,
        end: Annotated[
            datetime | None, Query(alias="to", description="TCA to, UTC if no zone")
        ] = None,
        max_km: Annotated[
            float, Query(gt=0, le=REPORT_KM, description="miss distance")
        ] = REPORT_KM,
        kind: Annotated[
            str | None, Query(description="pair kind, e.g. 'Starlink / uncontrolled'")
        ] = None,
        object_id: Annotated[
            int | None, Query(alias="object", ge=1, description="either side")
        ] = None,
        constellations: Annotated[
            bool, Query(description="include passes within a constellation (ADR-0011)")
        ] = False,
        limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 100,
    ) -> Approaches:
        found = current.approaches
        if found is None:
            raise HTTPException(503, "no screening in the lake yet")
        rows = found.select(
            start=_utc(start),
            end=_utc(end),
            max_km=max_km,
            kind=kind,
            object_id=object_id,
            constellations=constellations or (kind or "").startswith("within "),
        )
        shown = found.table.take(rows[:limit]).to_pylist()
        return Approaches(
            catalog=found.catalog,
            run_id=found.run_id,
            total=len(rows),
            approaches=[
                Approach(
                    **{k: r[k] for k in Approach.model_fields if k in r},
                    primary_name=current.name(r["primary_id"]),
                    secondary_name=current.name(r["secondary_id"]),
                )
                for r in shown
            ],
        )

    @app.get("/globe/catalog", response_model=GlobeCatalog)
    def globe_catalog(current: Current) -> Response:
        """Element sets for the propagator in the browser (ADR-0016), built once per commit."""
        return Response(
            current.globe_catalog,
            media_type="application/json",
            headers={COMMIT_HEADER: current.commit_id},
        )

    @app.get("/population", responses={503: {"description": "no population analysis yet"}})
    def population(current: Current) -> PopulationAnswer:
        found = current.population
        if found is None:
            raise HTTPException(503, "no population analysis in the lake yet")
        fields = set(PopulationAnswer.model_fields) - {"day", "catalog", "by_regime_and_type"}
        return PopulationAnswer(
            day=found.day,
            catalog=found.summary["gp_snapshot"],
            by_regime_and_type=[Group(**g) for g in found.breakdown],
            **{k: found.summary[k] for k in fields},
        )

    @app.get("/space-weather/latest", responses={503: {"description": "QuestDB is not reachable"}})
    def space_weather(request: Request) -> SpaceWeather:
        try:
            return SpaceWeather.model_validate(latest(request.app.state.store))
        except httpx.HTTPError as exc:
            raise HTTPException(503, f"QuestDB: {exc}") from exc
        except RuntimeError as exc:  # QuestDB answered with an error; the text names it
            raise HTTPException(503, str(exc)) from exc

    add_alerts(app, alerts_log)
    add_globe(app)
    return app


async def _keep_fresh(served: Served, every_s: float) -> None:
    while True:
        await asyncio.sleep(every_s)
        await anyio.to_thread.run_sync(served.refresh)


app = create_app()
