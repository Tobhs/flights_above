"""Reject routes that the aircraft's own position contradicts.

The route sources map a callsign to one stored route. Airlines move flight
numbers to other city pairs between schedule seasons, so the stored answer is
often a route the number used to fly. Measured near ORD on 2026-08-25: 16 of 34
answers were for city pairs whose great circle passes far from the aircraft.

Everything here is spherical, so the antimeridian, the poles and the southern
hemisphere need no special case.

Two known limits: a wrong route that happens to pass nearby is accepted, and so
is any route with an end within TERMINAL_RANGE_KM of the aircraft.
"""

from __future__ import annotations

import math

# Cross-track allowance. Aircraft do deviate for weather and airways, and long
# international legs wander more, so the limit scales with leg length - but
# never below 150 km. Calibrated against the sample above: the widest correct
# answer was 189 km on a ~4,000 km leg (YYZ-SAL); the tightest wrong one was
# 216 km on a ~600 km leg (RFD-SDF).
MIN_CROSS_TRACK_KM = 150.0
CROSS_TRACK_FRACTION = 0.06

# Below this the aircraft is manoeuvring near an airport, so one of its
# endpoints must be close by.
TERMINAL_ALT_FT = 10000
TERMINAL_RANGE_KM = 150.0

_EARTH_KM = 6371.0


def _hav_km(lat1, lon1, lat2, lon2):
    p1, l1, p2, l2 = map(math.radians, (lat1, lon1, lat2, lon2))
    dp, dl = p2 - p1, l2 - l1
    return 2 * _EARTH_KM * math.asin(math.sqrt(
        math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))


def _bearing(lat1, lon1, lat2, lon2):
    p1, l1, p2, l2 = map(math.radians, (lat1, lon1, lat2, lon2))
    dl = l2 - l1
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _cross_track_km(o_lat, o_lon, d_lat, d_lon, lat, lon):
    """Perpendicular distance from the aircraft to the great circle."""
    d13 = _hav_km(o_lat, o_lon, lat, lon) / _EARTH_KM
    t13 = math.radians(_bearing(o_lat, o_lon, lat, lon))
    t12 = math.radians(_bearing(o_lat, o_lon, d_lat, d_lon))
    return abs(math.asin(math.sin(d13) * math.sin(t13 - t12)) * _EARTH_KM)


def route_is_plausible(route, lat, lon, altitude_ft=None):
    """Whether a looked-up route can be true for an aircraft at (lat, lon).

    Returns True when the route has no coordinates to check against - the
    point is to reject demonstrable nonsense, not to discard everything that
    cannot be proven.
    """
    if not route or lat is None or lon is None:
        return True

    o_lat = route.get("origin_lat")
    o_lon = route.get("origin_lon")
    d_lat = route.get("destination_lat")
    d_lon = route.get("destination_lon")
    if None in (o_lat, o_lon, d_lat, d_lon):
        return True

    leg_km = _hav_km(o_lat, o_lon, d_lat, d_lon)
    if leg_km < 1.0:                      # origin == destination; nothing to test
        return True

    to_origin = _hav_km(lat, lon, o_lat, o_lon)
    to_dest = _hav_km(lat, lon, d_lat, d_lon)

    # 0. Close to either endpoint, accept without further question. Arrivals
    #    get vectored onto downwind legs and into holds, and departures turn
    #    out before turning on course, so cross-track distance means nothing
    #    within about 150 km of an airport. Checking this FIRST prevents the
    #    geometry below from rejecting perfectly good arrivals.
    if min(to_origin, to_dest) <= TERMINAL_RANGE_KM:
        return True

    # 1. Is the aircraft anywhere near the great circle between the two?
    limit = max(MIN_CROSS_TRACK_KM, leg_km * CROSS_TRACK_FRACTION)
    if _cross_track_km(o_lat, o_lon, d_lat, d_lon, lat, lon) > limit:
        return False

    # 2. Is it past either end? Being on the great circle is not enough - the
    #    extension of the line runs right round the planet.
    if to_origin > leg_km * 1.25 or to_dest > leg_km * 1.25:
        return False

    # 3. Low means near an airport, but rule 0 already established that no
    #    endpoint is close - so a low aircraft here is nowhere near either end
    #    of its claimed route. This is what catches a 700 ft aircraft over
    #    Chicago claiming HOU-LAS.
    if altitude_ft is not None and altitude_ft < TERMINAL_ALT_FT:
        return False

    return True


def describe_rejection(route, lat, lon, altitude_ft=None):
    """Why a route was rejected. For debug logging only."""
    o_lat, o_lon = route.get("origin_lat"), route.get("origin_lon")
    d_lat, d_lon = route.get("destination_lat"), route.get("destination_lon")
    if None in (o_lat, o_lon, d_lat, d_lon):
        return "no coordinates"
    leg = _hav_km(o_lat, o_lon, d_lat, d_lon)
    xt = _cross_track_km(o_lat, o_lon, d_lat, d_lon, lat, lon)
    return (f"{route.get('origin_iata')}-{route.get('destination_iata')} "
            f"leg={leg:.0f}km cross_track={xt:.0f}km "
            f"limit={max(MIN_CROSS_TRACK_KM, leg * CROSS_TRACK_FRACTION):.0f}km "
            f"alt={altitude_ft}")
