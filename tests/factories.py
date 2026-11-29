"""Shared test data builders."""

from __future__ import annotations

from typing import Any


def omm_record(**overrides: Any) -> dict[str, Any]:
    """An OMM record as CelesTrak serves it: numbers as JSON numbers."""
    record: dict[str, Any] = {
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "1998-067A",
        "EPOCH": "2026-11-28T12:34:56.789216",
        "MEAN_MOTION": 15.50103472,
        "ECCENTRICITY": 0.0004371,
        "INCLINATION": 51.6416,
        "RA_OF_ASC_NODE": 247.4627,
        "ARG_OF_PERICENTER": 130.536,
        "MEAN_ANOMALY": 325.0288,
        "EPHEMERIS_TYPE": 0,
        "CLASSIFICATION_TYPE": "U",
        "NORAD_CAT_ID": 25544,
        "ELEMENT_SET_NO": 999,
        "REV_AT_EPOCH": 49123,
        "BSTAR": 0.0001027,
        "MEAN_MOTION_DOT": 0.00016717,
        "MEAN_MOTION_DDOT": 0,
    }
    record.update(overrides)
    return record
