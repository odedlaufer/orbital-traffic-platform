// The WebAssembly build against the same reference as the Rust tests (fixture.json), in Node.
// Run after `wasm-bindgen --target nodejs --out-dir pkg-node`: node tests/wasm_check.mjs [pkg dir]
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";

const LIMIT_KM = 1e-5; // 1 cm, as in tests/fixture.rs
const COLUMNS = [
  "epoch_unix_s", "mean_motion", "eccentricity", "inclination", "raan", "arg_perigee",
  "mean_anomaly", "bstar", "down_unix_s",
];
const here = new URL(".", import.meta.url).pathname;
const pkg = resolve(process.argv[2] ?? resolve(here, "..", "pkg-node"));
const { Catalog } = createRequire(import.meta.url)(resolve(pkg, "propagate.js"));
const data = JSON.parse(readFileSync(resolve(here, "fixture.json"), "utf8"));
const floats = (values) => Float64Array.from(values, (v) => (v === null ? NaN : v));

function largestDifference(ours, theirs, label) {
  if (ours.length !== theirs.length) throw new Error(`${label}: ${ours.length} vs ${theirs.length}`);
  let largest = 0;
  for (let i = 0; i < ours.length; i += 3) {
    const theirsMissing = theirs[i] === null;
    if (Number.isNaN(ours[i]) !== theirsMissing) {
      throw new Error(`${label}, object ${i / 3}: ours ${ours[i]}, theirs ${theirs[i]}`);
    }
    if (!theirsMissing) {
      const d = Math.hypot(ours[i] - theirs[i], ours[i + 1] - theirs[i + 1], ours[i + 2] - theirs[i + 2]);
      largest = Math.max(largest, d);
    }
  }
  return largest;
}

function build(columns) {
  return new Catalog(...COLUMNS.map((name) => floats(columns[name])));
}

const catalog = build(data.columns);
let largest = 0;
data.times_unix_s.forEach((t, k) => {
  largest = Math.max(largest, largestDifference(catalog.teme(t), data.teme_km[k], `teme ${t}`));
  const fixed = catalog.fixed(t, data.ut1_minus_utc_s[k]);
  largest = Math.max(largest, largestDifference(fixed, data.fixed_km[k], `fixed ${t}`));
});
if (largest >= LIMIT_KM) throw new Error(`largest difference ${largest * 1e6} mm`);
console.log(`same positions as Python for ${catalog.length} objects: at most ${(largest * 1e6).toFixed(2)} mm`);

// One frame of a full catalog: the reference orbits repeated to 32,715 objects.
const n = 32_715;
const large = Object.fromEntries(
  COLUMNS.map((name) => [name, Array.from({ length: n }, (_, i) => data.columns[name][i % catalog.length])]),
);
const big = build(large);
const t = data.times_unix_s[1];
big.fixed(t, 0.1);
const started = performance.now();
const frames = 10;
for (let k = 0; k < frames; k += 1) big.fixed(t + 60 * k, 0.1);
console.log(`one frame of ${n} objects: ${((performance.now() - started) / frames).toFixed(1)} ms`);
