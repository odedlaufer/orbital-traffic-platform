//! The Rust positions against the Python ones (`globe/fixture.py`): the API's `position()` for TEME
//! and for which positions exist, Skyfield's ITRS for Earth-fixed positions.
//!
//! Measured when written: at most 1.9 mm, and 9.1 mm for a decaying object shortly before it comes
//! down. The limit is 1 cm.

use propagate::Catalog;
use serde_json::Value;

const LIMIT_KM: f64 = 1e-5; // 1 cm

fn fixture() -> Value {
    serde_json::from_str(include_str!("fixture.json")).expect("fixture.json")
}

fn floats(value: &Value) -> Vec<f64> {
    value
        .as_array()
        .expect("array")
        .iter()
        .map(|v| v.as_f64().unwrap_or(f64::NAN))
        .collect()
}

fn catalog(data: &Value) -> Catalog {
    let c = &data["columns"];
    let names = [
        "mean_motion",
        "eccentricity",
        "inclination",
        "raan",
        "arg_perigee",
        "mean_anomaly",
        "bstar",
    ];
    let columns: Vec<Vec<f64>> = names.iter().map(|n| floats(&c[*n])).collect();
    let refs: [&[f64]; 7] = std::array::from_fn(|i| columns[i].as_slice());
    Catalog::build(
        &floats(&c["epoch_unix_s"]),
        refs,
        &floats(&c["down_unix_s"]),
    )
    .expect("catalog")
}

/// Largest distance in km between matching positions; panics where only one side has one.
fn largest_difference(ours: &[f64], theirs: &[f64]) -> f64 {
    assert_eq!(ours.len(), theirs.len());
    let mut largest: f64 = 0.0;
    for (i, (a, b)) in ours.chunks_exact(3).zip(theirs.chunks_exact(3)).enumerate() {
        assert_eq!(
            a[0].is_nan(),
            b[0].is_nan(),
            "object {i}: ours {a:?}, theirs {b:?}"
        );
        if !a[0].is_nan() {
            let d = ((a[0] - b[0]).powi(2) + (a[1] - b[1]).powi(2) + (a[2] - b[2]).powi(2)).sqrt();
            largest = largest.max(d);
        }
    }
    largest
}

#[test]
fn teme_positions_are_those_of_python_sgp4() {
    let data = fixture();
    let catalog = catalog(&data);
    for (t, expected) in floats(&data["times_unix_s"])
        .iter()
        .zip(data["teme_km"].as_array().unwrap())
    {
        let largest = largest_difference(&catalog.teme(*t), &floats(expected));
        assert!(largest < LIMIT_KM, "{t}: {largest} km");
    }
}

#[test]
fn fixed_positions_are_those_of_skyfield() {
    let data = fixture();
    let catalog = catalog(&data);
    let times = floats(&data["times_unix_s"]);
    let dut1 = floats(&data["ut1_minus_utc_s"]);
    for ((t, d), expected) in times
        .iter()
        .zip(&dut1)
        .zip(data["fixed_km"].as_array().unwrap())
    {
        let largest = largest_difference(&catalog.fixed(*t, *d), &floats(expected));
        assert!(largest < LIMIT_KM, "{t}: {largest} km");
    }
}

#[test]
fn columns_of_different_length_are_refused() {
    let one = [1.0];
    let result = Catalog::build(&[0.0, 1.0], [&one; 7], &one);
    assert_eq!(
        result.err().as_deref(),
        Some("all columns need the same length")
    );
}
