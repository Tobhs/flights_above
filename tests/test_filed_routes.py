"""Checks for filed_routes. Needs homeassistant.

Run: python -m pytest tests/test_filed_routes.py
"""

import gzip
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
from custom_components.flights_above import filed_routes as fr  # noqa: E402

NOW = datetime(2026, 12, 22, 20, tzinfo=timezone.utc)
AIRPORTS = {
    "KMDW": (41.786, -87.753), "KHOU": (29.645, -95.279), "KSMF": (38.695, -121.591),
    "KDAL": (32.847, -96.852), "KVPS": (30.483, -86.525), "KBLV": (38.545, -89.835),
}


def _blob(**changes) -> tuple[bytes, str]:
    payload = {
        "format": "filedroutesdb/1",
        "built": "2026-12-22T18:36:21+00:00",
        "expires": "2027-01-01T18:36:21+00:00",
        "ladd_applied": "2026-12-15",
        "routes": {
            "SWA4395": {"l": [{"r": "KSMF-KDAL", "n": 7}, {"r": "KMDW-KHOU", "n": 99}]},
            "AAY1441": {"l": [{"r": "KVPS-KBLV", "n": 50}]},
        },
    } | changes
    blob = gzip.compress(json.dumps(payload).encode())
    return blob, hashlib.sha256(blob).hexdigest()


def test_a_good_file_is_stored_and_read(tmp_path):
    path = str(tmp_path / "f.sqlite")
    blob, sha = _blob()
    assert fr.install(blob, sha, path, NOW) == 2
    stored, legs = fr.read(path, ["SWA4395", "NOPE1"], NOW)
    assert stored == sha
    assert legs == {"SWA4395": [("KMDW", "KHOU", 99), ("KSMF", "KDAL", 7)]}


@pytest.mark.parametrize("changes", [
    {"expires": "2026-12-22T19:00:00+00:00"}, {"expires": None},
    {"ladd_applied": None}, {"ladd_applied": "2026-12-01"},
    {"format": "filedroutesdb/2"}, {"routes": {}}, {"routes": {"A1": ["x"]}},
])
def test_a_bad_file_is_refused_and_the_stored_one_kept(tmp_path, changes):
    path = str(tmp_path / "f.sqlite")
    good, good_sha = _blob()
    fr.install(good, good_sha, path, NOW)
    with pytest.raises(fr.FileRefused):
        fr.install(*_blob(**changes), path, NOW)
    assert fr.read(path, [], NOW)[0] == good_sha
    assert [p.name for p in tmp_path.iterdir()] == ["f.sqlite"]


def test_a_wrong_checksum_is_refused(tmp_path):
    with pytest.raises(fr.FileRefused):
        fr.install(_blob()[0], "0" * 64, str(tmp_path / "f.sqlite"), NOW)


def test_an_expired_or_broken_stored_file_is_deleted(tmp_path):
    path = tmp_path / "f.sqlite"
    fr.install(*_blob(), str(path), NOW)
    assert fr.read(str(path), ["SWA4395"], NOW + timedelta(days=11)) == (None, {})
    assert not path.exists()
    path.write_bytes(b"not a database, not a database")
    assert fr.read(str(path), ["SWA4395"], NOW) == (None, {})
    assert not path.exists()


def test_published_sha():
    sha = "a" * 64
    assert fr.published_sha(f"{sha}  filedroutesdb.json.gz\n") == sha
    assert fr.published_sha("nothing here") is None


def test_which_callsigns_are_worth_checking():
    legs = [("KMDW", "KHOU", 9)]
    assert fr.worth_checking("SWA4395", legs)
    assert not fr.worth_checking("SWA4395", [])
    assert not fr.worth_checking("N123AB", legs)
    assert not fr.worth_checking("EJA1", [("KMDW", d, 1) for d in ("A", "B", "C", "D")])


def _choose(legs, lat, lon, altitude=None, heading=None, rate=None):
    routes = []
    for origin, destination, seen in legs:
        (o_lat, o_lon), (d_lat, d_lon) = AIRPORTS[origin], AIRPORTS[destination]
        routes.append(({
            "leg": f"{origin}-{destination}",
            "origin_lat": o_lat, "origin_lon": o_lon,
            "destination_lat": d_lat, "destination_lon": d_lon,
        }, seen))
    chosen = fr.choose_leg(routes, lat, lon, altitude, heading, rate)
    return chosen and chosen["leg"]


def test_the_flights_of_issue_6():
    legs = [("KSMF", "KDAL", 999), ("KMDW", "KHOU", 1)]
    assert _choose(legs, 38.52, -89.98, None, 209.0) == "KMDW-KHOU"
    assert _choose([("KVPS", "KBLV", 1)], 38.545, -89.75, 925) == "KVPS-KBLV"


def test_direction_decides_between_a_leg_and_its_return():
    both = [("KMDW", "KHOU", 100), ("KHOU", "KMDW", 1)]
    assert _choose(both, 36.0, -91.6, 36000, 208) == "KMDW-KHOU"
    assert _choose(both, 36.0, -91.6, 36000, 28) == "KHOU-KMDW"
    # Near Midway: climbing means leaving it, descending means landing there,
    # whichever way the aircraft happens to be pointing.
    assert _choose(both, 41.7, -87.9, 3000, 60, 1800) == "KMDW-KHOU"
    assert _choose(both, 41.7, -87.9, 3000, 220, -900) == "KHOU-KMDW"


def test_a_filed_leg_that_cannot_be_right_is_not_used():
    assert _choose([("KMDW", "KHOU", 100)], 45.0, -110.0, 36000, 270) is None
    assert _choose([("KMDW", "KHOU", 100)], 36.0, -91.6, 36000, 28) is None
