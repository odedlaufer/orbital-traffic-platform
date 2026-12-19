//! SGP4 for every object of the catalog at one time, for the globe (ADR-0016).
//!
//! The same setup as the Python side (`screening.engine`): WGS-72 and the IAU sidereal time, which
//! python-sgp4 calls the improved mode. Positions are refused, as NaN, as in the API
//! (`api/positions.py`):
//!
//! - from the time the object came down, which the API works out once per commit
//!   (`api.positions.down_times`): after it SGP4 goes on with positions that mean nothing, and
//!   python-sgp4 and this crate differ there by up to hundreds of km;
//! - where SGP4 fails or puts the object below the surface (python-sgp4's error 6, which the Rust
//!   crate does not check);
//! - above escape speed, or more than 14 days from the epoch.
//!
//! Earth-fixed positions rotate TEME by the Greenwich mean sidereal time of UT1. Polar motion is
//! left out: a few metres at the height of a satellite.

use sgp4::{Constants, MinutesSinceEpoch, Orbit, Prediction, WGS72, iau_epoch_to_sidereal_time};
use wasm_bindgen::prelude::*;

const J2000_UNIX_S: f64 = 946_728_000.0; // 2000-01-01 12:00 UTC
const SECONDS_PER_JULIAN_YEAR: f64 = 86_400.0 * 365.25;
const EARTH_MU: f64 = 398_600.8; // km3/s2, WGS-72
const EARTH_RADIUS_KM: f64 = 6378.135; // WGS-72: python-sgp4 reports a decayed object below it
const MAX_FROM_EPOCH_S: f64 = 14.0 * 86_400.0;

fn years_since_j2000(unix_s: f64) -> f64 {
    (unix_s - J2000_UNIX_S) / SECONDS_PER_JULIAN_YEAR
}

fn minutes(seconds: f64) -> MinutesSinceEpoch {
    MinutesSinceEpoch(seconds / 60.0)
}

/// Every object's SGP4 constants, built once from columns of element sets.
#[wasm_bindgen]
pub struct Catalog {
    constants: Vec<Option<Constants>>,
    epoch_unix_s: Vec<f64>,
    down_unix_s: Vec<f64>, // NaN: never
}

#[wasm_bindgen]
impl Catalog {
    /// Columns of equal length: epoch as Unix seconds (UTC), mean motion in revolutions per day,
    /// angles in degrees, B* in 1/earth radii, and when the object came down as Unix seconds
    /// (NaN for never). An object whose elements SGP4 refuses gets no positions.
    #[wasm_bindgen(constructor)]
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        epoch_unix_s: &[f64],
        mean_motion: &[f64],
        eccentricity: &[f64],
        inclination: &[f64],
        raan: &[f64],
        arg_perigee: &[f64],
        mean_anomaly: &[f64],
        bstar: &[f64],
        down_unix_s: &[f64],
    ) -> Result<Catalog, JsError> {
        let columns = [
            mean_motion,
            eccentricity,
            inclination,
            raan,
            arg_perigee,
            mean_anomaly,
            bstar,
        ];
        Catalog::build(epoch_unix_s, columns, down_unix_s).map_err(|e| JsError::new(&e))
    }

    /// Number of objects, with or without positions.
    #[wasm_bindgen(getter)]
    pub fn length(&self) -> usize {
        self.constants.len()
    }

    /// TEME positions in km at `unix_s` (UTC): x, y, z per object, NaN where there is none.
    pub fn teme(&self, unix_s: f64) -> Vec<f64> {
        let mut out = vec![f64::NAN; 3 * self.constants.len()];
        for i in 0..self.constants.len() {
            if let Some(p) = self.position(i, unix_s) {
                out[3 * i..3 * i + 3].copy_from_slice(&p);
            }
        }
        out
    }

    /// Earth-fixed positions in km at `unix_s` (UTC), given UT1 - UTC in seconds.
    pub fn fixed(&self, unix_s: f64, ut1_minus_utc_s: f64) -> Vec<f64> {
        let theta = iau_epoch_to_sidereal_time(years_since_j2000(unix_s + ut1_minus_utc_s));
        let (sin, cos) = theta.sin_cos();
        let mut out = self.teme(unix_s);
        for p in out.chunks_exact_mut(3) {
            let (x, y) = (p[0], p[1]);
            p[0] = cos * x + sin * y;
            p[1] = -sin * x + cos * y;
        }
        out
    }
}

impl Catalog {
    /// `columns`: mean motion, eccentricity, inclination, RAAN, argument of perigee, mean
    /// anomaly, B*, in the units of `new`.
    pub fn build(
        epoch_unix_s: &[f64],
        columns: [&[f64]; 7],
        down_unix_s: &[f64],
    ) -> Result<Catalog, String> {
        let n = epoch_unix_s.len();
        if columns.iter().any(|c| c.len() != n) || down_unix_s.len() != n {
            return Err("all columns need the same length".to_owned());
        }
        let [
            mean_motion,
            eccentricity,
            inclination,
            raan,
            arg_perigee,
            mean_anomaly,
            bstar,
        ] = columns;
        let radians = core::f64::consts::PI / 180.0;
        let constants = (0..n)
            .map(|i| {
                let orbit = Orbit::from_kozai_elements(
                    &WGS72,
                    inclination[i] * radians,
                    raan[i] * radians,
                    eccentricity[i],
                    arg_perigee[i] * radians,
                    mean_anomaly[i] * radians,
                    mean_motion[i] * (core::f64::consts::PI / 720.0), // rev/day -> rad/min
                )
                .ok()?;
                let epoch = years_since_j2000(epoch_unix_s[i]);
                Constants::new(WGS72, iau_epoch_to_sidereal_time, epoch, bstar[i], orbit).ok()
            })
            .collect();
        Ok(Catalog {
            constants,
            epoch_unix_s: epoch_unix_s.to_vec(),
            down_unix_s: down_unix_s.to_vec(),
        })
    }

    fn position(&self, i: usize, unix_s: f64) -> Option<[f64; 3]> {
        let since_epoch_s = unix_s - self.epoch_unix_s[i];
        if since_epoch_s.abs() > MAX_FROM_EPOCH_S || unix_s >= self.down_unix_s[i] {
            return None;
        }
        let prediction: Prediction = self.constants[i]
            .as_ref()?
            .propagate(minutes(since_epoch_s))
            .ok()?;
        let [x, y, z] = prediction.position;
        let [vx, vy, vz] = prediction.velocity;
        let r = (x * x + y * y + z * z).sqrt();
        let bound = (vx * vx + vy * vy + vz * vz) * r < 2.0 * EARTH_MU;
        (bound && r >= EARTH_RADIUS_KM).then_some(prediction.position)
    }
}
