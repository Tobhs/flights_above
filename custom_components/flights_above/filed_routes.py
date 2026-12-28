"""Optional route source: filed US flight plans from FiledRoutesDB.

FiledRoutesDB (https://github.com/StrausbergAutomationWorks/FiledRoutesDB) is
one file, rebuilt daily, that maps a callsign to the legs recently filed for
it with the FAA. It is downloaded once a day and read locally, so no callsign
or position is sent anywhere.

The file leaves out aircraft whose owners asked the FAA not to have them
displayed, so it must not be used past its `expires` date or when it does not
say which FAA list was applied. Such a file is deleted.

Only imports from Home Assistant inside the methods that need it, so the rest
can be tested on its own.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

from .const import FILED_ROUTES_URL, USER_AGENT
from .route_check import (
    MIN_CROSS_TRACK_KM,
    TERMINAL_ALT_FT,
    TERMINAL_RANGE_KM,
    _bearing,
    _cross_track_km,
    _hav_km,
)

_LOGGER = logging.getLogger(__name__)

FILENAME = "flights_above_filed_routes.sqlite"
ASSET = "filedroutesdb.json.gz"
FORMAT = "filedroutesdb/1"

CHECK_INTERVAL = 6 * 3600  # look for a new file; it is only fetched if it changed
RETRY_INTERVAL = 3600
DOWNLOAD_TIMEOUT = 300
MAX_BYTES = 64 * 1024 * 1024  # the file is about 7 MB
MAX_SUMS_BYTES = 64 * 1024
MAX_LIST_AGE_DAYS = 14

# GitHub's answer to a release download has carried a header longer than aiohttp's
# default limit of 8190 bytes, which Home Assistant's shared session cannot raise.
MAX_HEADER_BYTES = 32768

# A filed plan is current, so it is only rejected on strong evidence. Real
# flights bend further off the great circle than a stored route is allowed to.
FILED_CROSS_TRACK_FRACTION = 0.25
AWAY_DEG = 120.0
AHEAD_DEG = 90.0
MAX_DETOUR = 0.12
CLIMB_FPM = 500
# With this many destinations on file, which one is being flown is a guess.
MAX_DESTINATIONS = 3
# A callsign that is a US registration: filed routes are a poor guide to these.
_US_TAIL = re.compile(r"^[LT]?N[1-9]\d{0,4}[A-Z]{0,2}$")


class FileRefused(Exception):
    """The file must not be used."""


def _date(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def refusal(meta: dict, now: datetime) -> str | None:
    """Why a file with this header must not be used, or None."""
    expires = _date(meta.get("expires"))
    if expires is None or now > expires:
        return "it has expired"
    applied = _date(meta.get("ladd_applied"))
    if applied is None:
        return "it does not say which FAA privacy list was applied"
    if (now - applied).days > MAX_LIST_AGE_DAYS:
        return "its FAA privacy list is too old"
    return None


def published_sha(text: str) -> str | None:
    """The checksum SHA256SUMS gives for the file."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == ASSET:
            return parts[0].lower()
    return None


def delete(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def install(blob: bytes, sha: str, path: str, now: datetime) -> int:
    """Check a downloaded file and store it. Returns the number of callsigns."""
    if hashlib.sha256(blob).hexdigest() != sha:
        raise FileRefused("the checksum does not match")
    try:
        payload = json.loads(gzip.decompress(blob))
    except (OSError, EOFError, ValueError) as err:
        raise FileRefused("it is not gzipped JSON") from err
    if not isinstance(payload, dict) or payload.get("format") != FORMAT:
        raise FileRefused("the format is not known")
    if reason := refusal(payload, now):
        raise FileRefused(reason)
    routes = payload.get("routes")
    if not isinstance(routes, dict) or not routes:
        raise FileRefused("it has no routes")

    def rows():
        for callsign, entry in routes.items():
            for leg in entry.get("l") or []:
                origin, _, destination = str(leg.get("r") or "").partition("-")
                if origin and destination:
                    yield callsign, origin, destination, int(leg.get("n") or 0)

    tmp = f"{path}.new"
    delete(tmp)
    con = sqlite3.connect(tmp)
    try:
        con.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        con.execute("CREATE TABLE routes (callsign TEXT, origin TEXT, destination TEXT, n INTEGER)")
        con.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            [("sha", sha), *((k, payload.get(k)) for k in ("built", "expires", "ladd_applied"))],
        )
        con.executemany("INSERT INTO routes VALUES (?, ?, ?, ?)", rows())
        con.execute("CREATE INDEX ix_callsign ON routes (callsign)")
        con.commit()
    except (sqlite3.Error, AttributeError, TypeError, ValueError) as err:
        con.close()
        delete(tmp)
        raise FileRefused(f"it could not be stored: {err}") from err
    con.close()
    os.replace(tmp, path)
    return len(routes)


def read(path: str, callsigns: list[str], now: datetime) -> tuple[str | None, dict]:
    """(checksum, {callsign: [(origin, destination, n), ...]}) from the stored file.

    A file that may no longer be used is deleted.
    """
    if not os.path.exists(path):
        return None, {}
    reason = None
    legs: dict[str, list[tuple[str, str, int]]] = {}
    meta: dict = {}
    try:
        con = sqlite3.connect(path)
        try:
            meta = dict(con.execute("SELECT k, v FROM meta"))
            reason = refusal(meta, now)
            if reason is None:
                for callsign in callsigns:
                    found = con.execute(
                        "SELECT origin, destination, n FROM routes "
                        "WHERE callsign = ? ORDER BY n DESC",
                        (callsign,),
                    ).fetchall()
                    if found:
                        legs[callsign] = found
        finally:
            con.close()
    except sqlite3.DatabaseError as err:
        reason = f"it could not be read: {err}"
    if reason:
        _LOGGER.warning("Deleted the filed routes file: %s", reason)
        delete(path)
        return None, {}
    return meta.get("sha"), legs


def worth_checking(callsign: str, legs: list[tuple[str, str, int]]) -> bool:
    """Whether the filed legs can say where this flight is going."""
    if not legs or _US_TAIL.match(callsign):
        return False
    return len({destination for _, destination, _ in legs}) <= MAX_DESTINATIONS


def _angle(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _fits(route: dict, lat: float, lon: float, heading: float | None) -> bool:
    """Whether the aircraft can be flying this filed leg."""
    origin = route["origin_lat"], route["origin_lon"]
    destination = route["destination_lat"], route["destination_lon"]
    leg = _hav_km(*origin, *destination)
    flown, left = _hav_km(*origin, lat, lon), _hav_km(lat, lon, *destination)
    if min(flown, left) <= TERMINAL_RANGE_KM:
        return True
    if _cross_track_km(*origin, *destination, lat, lon) > max(
        MIN_CROSS_TRACK_KM, leg * FILED_CROSS_TRACK_FRACTION
    ):
        return False
    if flown + left > leg * (1 + MAX_DETOUR):  # also past either end
        return False
    return heading is None or _angle(heading, _bearing(lat, lon, *destination)) <= AWAY_DEG


def choose_leg(
    routes: list[tuple[dict, int]],
    lat: float,
    lon: float,
    altitude_ft: float | None,
    heading: float | None,
    vertical_rate_fpm: float | None,
) -> dict | None:
    """The filed leg this aircraft is most likely flying, or None.

    routes: (route with coordinates, times seen) for every leg on file.
    """

    def rank(item: tuple[dict, int]) -> tuple[int, int, int]:
        route, seen = item
        # Low and climbing is near the origin, low and descending near the
        # destination. This tells A-B from B-A close to an airport.
        phase = 0
        if (altitude_ft is not None and altitude_ft < TERMINAL_ALT_FT
                and abs(vertical_rate_fpm or 0) > CLIMB_FPM):
            end = "origin" if vertical_rate_fpm > 0 else "destination"
            near = _hav_km(lat, lon, route[f"{end}_lat"], route[f"{end}_lon"])
            phase = 0 if near <= TERMINAL_RANGE_KM else 1
        behind = 0
        if heading is not None:
            bearing = _bearing(lat, lon, route["destination_lat"], route["destination_lon"])
            behind = 0 if _angle(heading, bearing) <= AHEAD_DEG else 1
        return phase, behind, -seen

    fitting = [item for item in routes if _fits(item[0], lat, lon, heading)]
    return min(fitting, key=rank)[0] if fitting else None


class FiledRoutes:
    """The stored file: one per Home Assistant, shared by every entry."""

    def __init__(self, hass) -> None:
        self._hass = hass
        self._path = hass.config.path(".storage", FILENAME)
        self._lock = asyncio.Lock()
        self._next_check = 0.0
        self._session = None

    async def async_legs(self, callsigns: list[str]) -> dict:
        """The filed legs of these callsigns."""
        _, legs = await self._hass.async_add_executor_job(
            read, self._path, callsigns, datetime.now(timezone.utc)
        )
        return legs

    async def async_delete(self) -> None:
        async with self._lock:
            self._next_check = 0.0
            await self._hass.async_add_executor_job(delete, self._path)

    async def _get(self, name: str, limit: int) -> bytes:
        if self._session is None or self._session.closed:
            from homeassistant.helpers.aiohttp_client import async_create_clientsession

            self._session = async_create_clientsession(
                self._hass, max_line_size=MAX_HEADER_BYTES, max_field_size=MAX_HEADER_BYTES
            )
        async with asyncio.timeout(DOWNLOAD_TIMEOUT):
            async with self._session.get(
                FILED_ROUTES_URL + name, headers={"User-Agent": USER_AGENT}
            ) as resp:
                resp.raise_for_status()
                body = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    body += chunk
                    if len(body) > limit:
                        raise FileRefused(f"{name} is too large")
                return bytes(body)

    async def async_refresh(self) -> None:
        """Download the current file if it is new. Never raises."""
        if self._lock.locked() or time.monotonic() < self._next_check:
            return
        async with self._lock:
            self._next_check = time.monotonic() + RETRY_INTERVAL
            now = datetime.now(timezone.utc)
            try:
                sha = published_sha((await self._get("SHA256SUMS", MAX_SUMS_BYTES)).decode())
                if sha is None:
                    raise FileRefused("no checksum is published for it")
                stored, _ = await self._hass.async_add_executor_job(read, self._path, [], now)
                if stored != sha:
                    blob = await self._get(ASSET, MAX_BYTES)
                    count = await self._hass.async_add_executor_job(
                        install, blob, sha, self._path, now
                    )
                    _LOGGER.debug("Stored filed routes for %d callsigns", count)
            except FileRefused as err:
                _LOGGER.warning("Did not use the filed routes file: %s", err)
            except Exception as err:  # noqa: BLE001 - routes are optional
                _LOGGER.warning("Could not download filed routes: %r", err)
            else:
                self._next_check = time.monotonic() + CHECK_INTERVAL
