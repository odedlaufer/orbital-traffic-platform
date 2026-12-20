// The 3D globe (FR-VIS1, ADR-0016): every object of the served lake commit, with positions
// computed here by the propagator in WebAssembly, close approaches under 1 km shown around their
// time of closest approach (TCA) as a mark where the two meet and a line from each object to it,
// and a time slider over the 72 hours of the screening.
import init, { Catalog } from "/globe/static/pkg/propagate.js";

/* global Cesium */
const TYPES = {
  PAY: { label: "Payload", color: "#338ced" },
  "R/B": { label: "Rocket body", color: "#e76624" },
  DEB: { label: "Debris", color: "#00a888" },
  UNK: { label: "Unknown", color: "#8c8c8c" },
};
const COLUMNS = [
  "epoch_unix_s", "mean_motion", "eccentricity", "inclination", "raan", "arg_perigee",
  "mean_anomaly", "bstar", "down_unix_s",
];
const HOURS = 72; // the screening's look-ahead
const UPDATE_MS = 100; // positions are computed at most this often
const APPROACH_KM = 1;
const LINE_WINDOW_S = 600; // a close approach is drawn from 10 minutes before to 10 after
const APPROACH_LOAD_S = 3600; // approaches are loaded for an hour around the clock
const LINE_COLOR = "#ffffff";

const status = document.getElementById("status");
const legend = document.getElementById("legend");
const approachText = document.getElementById("approaches");
const details = document.getElementById("details");
window.globeStatus = { ready: false };

const floats = (values) => Float64Array.from(values, (v) => (v === null ? NaN : v));
const unixSeconds = (julian) => Cesium.JulianDate.toDate(julian).getTime() / 1000;
// "20261215T101800Z", the time the catalog snapshot was taken, as a Date
const snapshotTime = (name) =>
  new Date(name.replace(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$/, "$1-$2-$3T$4:$5:$6Z"));
const iso = (unix) => new Date(unix * 1000).toISOString();
const number = (n) => n.toLocaleString("en-US");

async function json(url) {
  const response = await fetch(url);
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(`${url}: ${response.status} ${body.detail ?? response.statusText}`);
  }
  return response.json();
}

function showLegend(types, kinds) {
  const counts = {};
  for (const t of types) counts[t] = (counts[t] ?? 0) + 1;
  legend.replaceChildren(
    ...kinds.map((kind) => {
      const item = document.createElement("li");
      item.innerHTML =
        `<span class="swatch" style="background:${TYPES[kind].color}"></span>` +
        `<span>${TYPES[kind].label}</span><span class="count">${number(counts[kind] ?? 0)}</span>`;
      return item;
    }),
    Object.assign(document.createElement("li"), {
      innerHTML: `<span class="line"></span><span>Close approach under ${APPROACH_KM} km</span>`,
    }),
  );
}

function makeViewer(start, now) {
  const viewer = new Cesium.Viewer("globe", {
    baseLayer: Cesium.ImageryLayer.fromProviderAsync(
      Cesium.TileMapServiceImageryProvider.fromUrl(
        Cesium.buildModuleUrl("Assets/Textures/NaturalEarthII"),
      ),
    ),
    baseLayerPicker: false,
    geocoder: false,
    homeButton: true,
    sceneModePicker: false,
    navigationHelpButton: false,
    fullscreenButton: false,
    infoBox: false,
    selectionIndicator: false,
    animation: true,
    timeline: true,
  });
  const stop = Cesium.JulianDate.addHours(start, HOURS, new Cesium.JulianDate());
  const inside = Cesium.JulianDate.greaterThanOrEquals(now, start) && Cesium.JulianDate.lessThan(now, stop);
  Object.assign(viewer.clock, {
    startTime: start.clone(),
    currentTime: (inside ? now : start).clone(),
    stopTime: stop,
    clockRange: Cesium.ClockRange.LOOP_STOP,
    multiplier: 60,
    shouldAnimate: true,
  });
  viewer.timeline.zoomTo(start, stop);
  return viewer;
}

async function main() {
  const [, data] = await Promise.all([init(), json("/globe/catalog")]);
  const count = data.norad_id.length;
  const catalog = new Catalog(...COLUMNS.map((name) => floats(data[name])));
  const index = new Map(data.norad_id.map((id, i) => [id, i]));
  const kinds = Object.keys(TYPES).filter((kind) => data.object_type.includes(kind));
  showLegend(data.object_type, kinds);

  // The slider covers the 72 hours screened from the catalog's time; it starts at now if inside.
  const taken = snapshotTime(data.catalog);
  const viewer = makeViewer(
    Cesium.JulianDate.fromDate(Number.isNaN(taken.getTime()) ? new Date() : taken),
    Cesium.JulianDate.fromDate(new Date()),
  );
  window.globeViewer = viewer; // for tests and the browser console
  const points = viewer.scene.primitives.add(new Cesium.PointPrimitiveCollection());
  const colors = Object.fromEntries(
    Object.entries(TYPES).map(([kind, t]) => [kind, Cesium.Color.fromCssColorString(t.color)]),
  );
  for (let i = 0; i < count; i += 1) {
    points.add({
      show: false,
      position: Cesium.Cartesian3.ZERO,
      pixelSize: 3,
      color: colors[data.object_type[i]] ?? colors.UNK,
      id: i,
    });
  }
  const lines = viewer.scene.primitives.add(new Cesium.PolylineCollection());
  const marks = viewer.scene.primitives.add(new Cesium.PointPrimitiveCollection());
  const lineColor = Cesium.Color.fromCssColorString(LINE_COLOR);
  const lineMaterial = Cesium.Material.fromType("Color", { color: lineColor.withAlpha(0.9) });

  // Where the two objects of an approach are at its TCA: the propagator on just those two.
  function meetingPoint(i, j, unix) {
    const pair = new Catalog(...COLUMNS.map((name) => floats([data[name][i], data[name][j]])));
    const p = pair.fixed(unix, data.ut1_minus_utc_s);
    pair.free();
    if (p.some(Number.isNaN)) return null;
    return new Cesium.Cartesian3(((p[0] + p[3]) / 2) * 1e3, ((p[1] + p[4]) / 2) * 1e3, ((p[2] + p[5]) / 2) * 1e3);
  }

  let km = new Float64Array(0);
  let shownNow = 0;
  const scratch = new Cesium.Cartesian3();
  const at = (i, result) =>
    Cesium.Cartesian3.fromElements(km[3 * i] * 1e3, km[3 * i + 1] * 1e3, km[3 * i + 2] * 1e3, result);

  let approaches = [];
  let loaded = { from: Infinity, to: -Infinity, loading: false };
  async function loadApproaches(unix) {
    loaded.loading = true;
    const from = unix - APPROACH_LOAD_S;
    const to = unix + APPROACH_LOAD_S;
    try {
      const found = await json(
        `/conjunctions?from=${iso(from)}&to=${iso(to)}&max_km=${APPROACH_KM}&limit=1000`,
      );
      approaches = found.approaches
        .filter((a) => index.has(a.primary_id) && index.has(a.secondary_id))
        .map((a) => {
          const i = index.get(a.primary_id);
          const j = index.get(a.secondary_id);
          const at = Date.parse(a.tca) / 1000;
          return { ...a, i, j, at, meet: meetingPoint(i, j, at) };
        })
        .filter((a) => a.meet);
      loaded = { from, to, loading: false, total: found.total };
    } catch (error) {
      approaches = [];
      loaded = { from, to, loading: false, total: 0 };
      approachText.textContent = `No close approaches: ${error.message}`;
    }
  }

  function drawApproaches(unix) {
    if (!loaded.loading && (unix < loaded.from + LINE_WINDOW_S || unix > loaded.to - LINE_WINDOW_S)) {
      loadApproaches(unix);
    }
    const near = approaches.filter((a) => Math.abs(a.at - unix) <= LINE_WINDOW_S);
    while (marks.length < near.length) {
      marks.add({ show: false, pixelSize: 7, color: Cesium.Color.TRANSPARENT, outlineColor: lineColor, outlineWidth: 2 });
    }
    while (lines.length < 2 * near.length) lines.add({ width: 1.5, material: lineMaterial, show: false });
    for (let k = 0; k < marks.length; k += 1) {
      const a = near[k];
      const mark = marks.get(k);
      mark.show = Boolean(a);
      if (a) mark.position = a.meet;
      [a?.i, a?.j].forEach((obj, side) => {
        const line = lines.get(2 * k + side);
        line.show = Boolean(a) && !Number.isNaN(km[3 * obj]);
        if (line.show) line.positions = [at(obj, new Cesium.Cartesian3()), a.meet];
      });
    }
    for (let k = 2 * marks.length; k < lines.length; k += 1) lines.get(k).show = false;
    approachText.textContent =
      `${number(near.length)} close approaches under ${APPROACH_KM} km within 10 minutes of the ` +
      `shown time: a ring where the two meet, a line from each` + (loaded.total > approaches.length ? ` (first ${number(approaches.length)} of ` +
      `${number(loaded.total)} in this two-hour window loaded)` : "") + ".";
  }

  function update(julian) {
    const began = performance.now();
    const unix = unixSeconds(julian);
    km = catalog.fixed(unix, data.ut1_minus_utc_s);
    const propagated = performance.now();
    shownNow = 0;
    for (let i = 0; i < count; i += 1) {
      const point = points.get(i);
      const x = km[3 * i];
      if (Number.isNaN(x)) {
        point.show = false;
        continue;
      }
      point.position = at(i, scratch);
      point.show = true;
      shownNow += 1;
    }
    drawApproaches(unix);
    Object.assign(window.globeStatus, {
      shown: shownNow,
      propagate_ms: propagated - began,
      update_ms: performance.now() - began,
    });
  }

  update(viewer.clock.currentTime);
  let last = performance.now();
  viewer.clock.onTick.addEventListener((clock) => {
    const now = performance.now();
    if (now - last >= UPDATE_MS) {
      last = now;
      update(clock.currentTime);
    }
  });

  const handler = new Cesium.ScreenSpaceEventHandler(viewer.scene.canvas);
  handler.setInputAction(async (click) => {
    const picked = viewer.scene.pick(click.position);
    if (!picked || typeof picked.id !== "number" || picked.collection !== points) return;
    const id = data.norad_id[picked.id];
    details.hidden = false;
    details.textContent = `Loading ${id}…`;
    try {
      const t = iso(unixSeconds(viewer.clock.currentTime));
      const [object, where] = await Promise.all([
        json(`/objects/${id}`),
        json(`/objects/${id}/position?t=${t}`).catch((error) => ({ problem: error.message })),
      ]);
      const rows = [
        ["NORAD ID", id],
        ["Type", TYPES[object.object_type]?.label ?? object.object_type ?? "unknown"],
        ["Elements of", object.elements
          ? object.elements.epoch.replace("T", " ").slice(0, 16) + " UTC"
          : "not in the latest catalog"],
        ...(where.problem
          ? [["Position", where.problem]]
          : [
              ["Height", `${number(Math.round(where.height_km))} km`],
              ["Latitude", `${where.latitude_deg.toFixed(2)}°`],
              ["Longitude", `${where.longitude_deg.toFixed(2)}°`],
            ]),
      ];
      details.innerHTML = `<h2></h2><dl></dl>`;
      details.querySelector("h2").textContent = object.name ?? `Object ${id}`;
      details.querySelector("dl").append(
        ...rows.flatMap(([k, v]) => [
          Object.assign(document.createElement("dt"), { textContent: k }),
          Object.assign(document.createElement("dd"), { textContent: String(v) }),
        ]),
      );
    } catch (error) {
      details.innerHTML = "";
      details.append(Object.assign(document.createElement("p"), { className: "error", textContent: error.message }));
    }
  }, Cesium.ScreenSpaceEventType.LEFT_CLICK);

  const removeListener = viewer.scene.postRender.addEventListener(() => {
    removeListener();
    const seconds = performance.now() / 1000;
    Object.assign(window.globeStatus, { ready: true, seconds, objects: count });
    status.textContent =
      `Ready in ${seconds.toFixed(1)} s: ${number(count)} objects, ${number(shownNow)} with a ` +
      `position now. Catalog ${data.catalog}, lake commit ${data.commit.slice(0, 12)}.`;
  });
}

main().catch((error) => {
  window.globeStatus = { ready: false, error: error.message };
  status.className = "error";
  status.textContent = `The globe could not start: ${error.message}`;
});
