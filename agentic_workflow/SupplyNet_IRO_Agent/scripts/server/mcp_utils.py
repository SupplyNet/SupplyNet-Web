"""Shared provider access and route geometry. Run servers from scripts with python -m server.<name>."""

import asyncio
import math
import os
import sys
import time
from typing import Any

import httpx
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field, TypeAdapter

load_dotenv()
TIMEOUT = float(os.getenv("HTTP_TIMEOUT_SECONDS", "15"))
OSRM = os.getenv("OSRM_BASE_URL", "https://router.project-osrm.org").rstrip("/")
NOMINATIM = os.getenv("NOMINATIM_URL", "https://nominatim.openstreetmap.org").rstrip("/")
HEADERS = {"User-Agent": os.getenv("SUPPLYNET_USER_AGENT", "SupplyNetIRO/1.0 (route planning)")}
PORTS = {"news": 8001, "weather": 8002, "toll": 8003, "osrm": 8004}


_payload_adapter = TypeAdapter(Any)


def raw_text(payload: Any) -> str:
    """Serialize provider data for the MCP text content channel."""
    encoded = _payload_adapter.dump_json(payload)
    return encoded.decode("utf-8")


def endpoint(name):
    return os.getenv(f"{name.upper()}_MCP_URL", f"http://127.0.0.1:{PORTS[name]}/mcp")


def serve(mcp: FastMCP, name: str):
    if "--stdio" in sys.argv:
        mcp.run(transport="stdio", show_banner=False)
    else:
        mcp.run(transport="streamable-http", host="127.0.0.1", port=PORTS[name])


def clean(name: str) -> str:
    name = " ".join(name.split())
    if not 1 <= len(name) <= 100:
        raise ToolError("Enter a location of 1–100 characters.")
    return name


def locations(cities: list[str]) -> list[str]:
    if not 1 <= len(cities) <= 25:
        raise ToolError("Provide 1–25 locations.")
    names = [clean(city) for city in cities]
    return list(dict.fromkeys(names))


def words(text: str) -> list[str]:
    """Split case-insensitive words at spaces and punctuation."""
    characters = []
    for character in text.casefold():
        if character.isalnum() or character == "_":
            characters.append(character)
        else:
            characters.append(" ")
    return "".join(characters).split()


async def fetch(url: str, params: dict, *, raw=False):
    provider = httpx.URL(url).host
    try:
        async with httpx.AsyncClient(headers=HEADERS, timeout=TIMEOUT, follow_redirects=True) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
    except httpx.HTTPStatusError as error:
        raise ToolError(f"{provider} returned HTTP {error.response.status_code}.") from error
    except httpx.RequestError as error:
        raise ToolError(f"Could not reach {provider}.") from error

    if raw:
        return response.content
    try:
        return response.json()
    except ValueError as error:
        raise ToolError(f"{provider} returned invalid JSON.") from error


class GeoPoint(BaseModel):
    name: str
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    source: str = "nominatim"


def haversine_km(start, end) -> float:
    start_lat, start_lon = map(math.radians, start)
    end_lat, end_lon = map(math.radians, end)
    latitude_step = math.sin((end_lat - start_lat) / 2) ** 2
    longitude_step = math.sin((end_lon - start_lon) / 2) ** 2
    fraction = latitude_step + math.cos(start_lat) * math.cos(end_lat) * longitude_step
    earth_radius_km = 6371
    return 2 * earth_radius_km * math.asin(math.sqrt(min(1, fraction)))


_geo_lock = asyncio.Lock()
_geo_cache = {}
_next_request = 0.0


async def _lookup(method, **params):
    """Serialize public Nominatim requests and cache results within this process."""
    global _next_request
    key = (method, tuple(params.items()))
    async with _geo_lock:
        if key in _geo_cache:
            return _geo_cache[key]
        await asyncio.sleep(max(0, _next_request - time.monotonic()))
        _next_request = time.monotonic() + 1.1
        data = await fetch(
            f"{NOMINATIM}/{method}", {**params, "format": "jsonv2", "accept-language": "en"}
        )
        if len(_geo_cache) >= 512:
            _geo_cache.pop(next(iter(_geo_cache)))
        _geo_cache[key] = data
        return data


async def geocode(name: str) -> GeoPoint:
    name = clean(name)
    hits = await _lookup("search", q=name, limit=1)
    if not hits or not isinstance(hits, list):
        raise ToolError(f"Location not found: {name}")
    return GeoPoint(name=name, lat=hits[0]["lat"], lng=hits[0]["lon"])


async def city_at(lat: float, lon: float) -> str | None:
    result = await _lookup("reverse", lat=round(lat, 5), lon=round(lon, 5), zoom=10)
    address = result.get("address", {})
    for level in ("city", "town", "village", "municipality", "county"):
        name = address.get(level)
        if name:
            return name
    return None


async def roads(points: list[GeoPoint], alternatives=True, include_geometry=True) -> dict:
    """Keep OSRM units, snapped waypoints, node annotations and route order intact."""
    if not 2 <= len(points) <= 25:
        raise ToolError("Provide an origin, a destination and up to 23 waypoints.")
    coords = ";".join(f"{p.lng},{p.lat}" for p in points)
    data = await fetch(
        f"{OSRM}/route/v1/driving/{coords}",
        {
            "alternatives": str(alternatives).lower(),
            "overview": "full" if include_geometry else "false",
            "geometries": "geojson",
            "annotations": "nodes",
        },
    )
    if not isinstance(data, dict) or data.get("code") != "Ok" or not data.get("routes"):
        raise ToolError("OSRM found no road route.")
    return data
