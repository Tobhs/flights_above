"""Checks for route_check. Run: python -m pytest tests/test_route_check.py"""

import importlib.util
import math
from pathlib import Path

import pytest

_PATH = Path(__file__).parents[1] / "custom_components/flights_above/route_check.py"
_SPEC = importlib.util.spec_from_file_location("route_check", _PATH)
route_check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(route_check)

AIRPORTS = {
    "AKL": (-37.008, 174.792), "AMS": (52.309, 4.764), "ANC": (61.174, -149.996),
    "BLV": (38.545, -89.835), "BOS": (42.364, -71.005), "BRU": (50.901, 4.484),
    "BWI": (39.175, -76.668), "CDG": (49.010, 2.548), "CPT": (-33.965, 18.602),
    "HND": (35.553, 139.781), "HOU": (29.645, -95.279), "JNB": (-26.139, 28.246),
    "LAX": (33.942, -118.408), "LHR": (51.470, -0.454), "MDW": (41.785, -87.752),
    "NRT": (35.765, 140.386), "PWM": (43.646, -70.309), "SCL": (-33.393, -70.786),
    "SYD": (-33.946, 151.177), "VPS": (30.483, -86.525),
}


def _route(origin, destination):
    (o_lat, o_lon), (d_lat, d_lon) = AIRPORTS[origin], AIRPORTS[destination]
    return {
        "origin_lat": o_lat, "origin_lon": o_lon,
        "destination_lat": d_lat, "destination_lon": d_lon,
    }


def _point_along(origin, destination, frac):
    """The point `frac` of the way along the great circle."""
    vectors = []
    for lat, lon in (AIRPORTS[origin], AIRPORTS[destination]):
        p, l = math.radians(lat), math.radians(lon)
        vectors.append((math.cos(p) * math.cos(l), math.cos(p) * math.sin(l), math.sin(p)))
    a, b = vectors
    d = math.acos(sum(i * j for i, j in zip(a, b)))
    ka, kb = math.sin((1 - frac) * d) / math.sin(d), math.sin(frac * d) / math.sin(d)
    x, y, z = (ka * i + kb * j for i, j in zip(a, b))
    return math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x))


@pytest.mark.parametrize("frac", [0.02, 0.3, 0.5, 0.7, 0.98])
@pytest.mark.parametrize("leg", [
    ("ANC", "NRT"), ("LHR", "HND"), ("SYD", "LAX"), ("AKL", "SCL"),
    ("JNB", "CPT"), ("AMS", "BRU"), ("MDW", "HOU"), ("VPS", "BLV"),
])
def test_an_aircraft_on_the_route_keeps_it(leg, frac):
    lat, lon = _point_along(*leg, frac)
    assert route_check.route_is_plausible(_route(*leg), lat, lon, 35000)


@pytest.mark.parametrize(("leg", "lat", "lon", "altitude"), [
    (("BWI", "PWM"), 38.52, -89.98, None),    # issue 6: SWA4395 over Belleville, IL
    (("VPS", "BOS"), 38.545, -89.75, 925),    # issue 6: AAY1441 landing at BLV
    (("LHR", "HND"), 27.0, 31.0, 35000),
    (("ANC", "NRT"), 38.0, -98.0, 35000),
    (("AMS", "BRU"), 50.03, 8.57, 8000),
    (("LHR", "CDG"), 51.29, 6.77, 30000),
])
def test_an_aircraft_nowhere_near_the_route_loses_it(leg, lat, lon, altitude):
    assert not route_check.route_is_plausible(_route(*leg), lat, lon, altitude)


def test_nothing_to_check_is_not_a_rejection():
    route = _route("BWI", "PWM") | {"origin_lat": None}
    assert route_check.route_is_plausible(route, 38.52, -89.98)
    assert route_check.route_is_plausible(None, 38.52, -89.98)
