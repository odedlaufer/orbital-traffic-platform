"""The Rust propagator is tested against `globe/propagate/tests/fixture.json` (ADR-0016)."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest

from globe.fixture import OUTPUT, reference, render

POSITION_KM = 1e-6  # 1 mm; a Mac (arm64) and Linux (x86_64) differed by 5.3 micrometres at most
RELATIVE = 1e-12  # elements and times: the two differed in the last digit only


def same(ours: Any, stored: Any, path: str, close: Any) -> None:
    if isinstance(stored, dict):
        assert isinstance(ours, dict) and ours.keys() == stored.keys(), path
        for key, value in stored.items():
            kind = positions if key.endswith("_km") else close
            same(ours[key], value, f"{path}.{key}", kind)
    elif isinstance(stored, list):
        assert isinstance(ours, list) and len(ours) == len(stored), path
        for i, (a, b) in enumerate(zip(ours, stored, strict=True)):
            same(a, b, f"{path}[{i}]", close)
    elif isinstance(stored, float) and isinstance(ours, float):
        assert close(ours, stored), f"{path}: {ours!r} here, {stored!r} in the file"
    else:  # None where a position is refused, kinds, whole numbers
        assert ours == stored, f"{path}: {ours!r} here, {stored!r} in the file"


def positions(a: float, b: float) -> bool:
    return abs(a - b) <= POSITION_KM


def elements(a: float, b: float) -> bool:
    return math.isclose(a, b, rel_tol=RELATIVE)


def test_fixture_is_what_the_python_code_gives_today() -> None:
    """After a deliberate change of positions or of the rules for them: `make globe-fixture`."""
    same(json.loads(render(reference())), json.loads(OUTPUT.read_text()), "fixture", elements)


def test_a_moved_position_or_a_new_refusal_is_noticed() -> None:
    stored = json.loads(OUTPUT.read_text())
    moved = json.loads(OUTPUT.read_text())
    i = next(i for i, x in enumerate(moved["teme_km"][1]) if x is not None)
    moved["teme_km"][1][i] += 2 * POSITION_KM
    refused = json.loads(OUTPUT.read_text())
    refused["fixed_km"][1][i] = None
    for changed in (moved, refused):
        with pytest.raises(AssertionError):
            same(changed, stored, "fixture", elements)
