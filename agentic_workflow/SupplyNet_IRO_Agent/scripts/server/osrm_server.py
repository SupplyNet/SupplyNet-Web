"""Return OSRM data in provider order. Route selection belongs to the caller."""

import math
from bisect import bisect_left

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

if __package__:
    from . import mcp_utils
else:  # Direct file launch from MCP clients
    import mcp_utils

mcp = FastMCP("OSRMServer")
CHECKPOINT_SPACING_KM = 80
MAX_CHECKPOINT_SEGMENTS = 5


class ShipmentPoint(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)

    name: str | None = None


class Shipment(BaseModel):
    origin: ShipmentPoint
    destination: ShipmentPoint


class Checkpoint(BaseModel):
    sequence: int
    city: str
    lat: float
    lng: float
    km_from_origin: float | None = None


async def _checkpoints(road: dict, points: list[mcp_utils.GeoPoint]) -> list[Checkpoint]:
    """Sample by travelled distance, retaining endpoints and named waypoints."""
    # GeoJSON uses longitude first. Distance calculations use latitude first.
    coordinates = [(lat, lon) for lon, lat in road["geometry"]["coordinates"]]
    distances = [0.0]
    for index in range(1, len(coordinates)):
        segment_km = mcp_utils.haversine_km(coordinates[index - 1], coordinates[index])
        distances.append(distances[-1] + segment_km)
    route_length = distances[-1]
    if route_length <= 0:
        raise ToolError("Empty OSRM road geometry.")

    names = {0: points[0].name, len(coordinates) - 1: points[-1].name}
    previous_index = 0
    for waypoint in points[1:-1]:
        nearest_index = previous_index
        nearest_km = math.inf
        for index in range(previous_index, len(coordinates)):
            distance_km = mcp_utils.haversine_km(coordinates[index], (waypoint.lat, waypoint.lng))
            if distance_km < nearest_km:
                nearest_km = distance_km
                nearest_index = index
        names.setdefault(nearest_index, waypoint.name)
        previous_index = nearest_index

    # Bound calls to public reverse geocoding even on long trips.
    segment_count = math.ceil(route_length / CHECKPOINT_SPACING_KM)
    segment_count = min(MAX_CHECKPOINT_SEGMENTS, segment_count)
    for segment in range(1, segment_count):
        if len(names) >= 25:
            break
        target_km = route_length * segment / segment_count
        index = bisect_left(distances, target_km)
        if index in names:
            continue
        lat, lon = coordinates[index]
        try:
            city = await mcp_utils.city_at(lat, lon)
        except ToolError:
            city = None
        if city not in names.values():
            names[index] = city or f"{lat:.5f}, {lon:.5f}"

    checkpoints = []
    provider_distance_km = road["distance"] / 1000
    for sequence, index in enumerate(sorted(names), start=1):
        lat, lon = coordinates[index]
        progress = distances[index] / route_length
        checkpoints.append(
            Checkpoint(
                sequence=sequence,
                city=names[index],
                lat=lat,
                lng=lon,
                km_from_origin=round(progress * provider_distance_km, 3),
            )
        )
    return checkpoints


async def _places(origin: str, destination: str, waypoints: list[str]) -> list[mcp_utils.GeoPoint]:
    if len(waypoints) > 23:
        raise ToolError("Provide at most 23 waypoints.")
    return [await mcp_utils.geocode(name) for name in [origin, *waypoints, destination]]


@mcp.tool(output_schema=None)
async def geocode_location(location_name: str) -> str:
    """Resolve a place using OpenStreetMap Nominatim."""
    point = await mcp_utils.geocode(location_name)
    return mcp_utils.raw_text(point)


@mcp.tool(output_schema=None)
async def get_route(origin: str, destination: str) -> str:
    """Return OSRM alternatives in metres and seconds with GeoJSON and node IDs."""
    points = await _places(origin, destination, [])
    response = await mcp_utils.roads(points)
    return mcp_utils.raw_text(response)


@mcp.tool(output_schema=None)
async def get_route_summary(origin: str, destination: str) -> str:
    """Return OSRM data without geometry."""
    points = await _places(origin, destination, [])
    response = await mcp_utils.roads(points, include_geometry=False)
    return mcp_utils.raw_text(response)


@mcp.tool(output_schema=None)
async def get_route_with_waypoints(origin: str, waypoints: list[str], destination: str) -> str:
    """Return the OSRM response for a route through the supplied waypoints."""
    if not waypoints:
        raise ToolError("Provide at least one waypoint.")
    points = await _places(origin, destination, waypoints)
    response = await mcp_utils.roads(points, alternatives=False)
    return mcp_utils.raw_text(response)


@mcp.tool(output_schema=None)
async def extract_route_checkpoints(origin: str, destination: str, route_index: int = 0) -> str:
    """Sample the requested OSRM alternative, indexed from zero."""
    points = await _places(origin, destination, [])
    response = await mcp_utils.roads(points)
    routes = response["routes"]
    if not 0 <= route_index < len(routes):
        raise ToolError("Invalid route index.")
    checkpoints = await _checkpoints(routes[route_index], points)
    return mcp_utils.raw_text(checkpoints)


@mcp.tool(output_schema=None)
async def optimize_route(shipment: Shipment, include_geometry: bool = True) -> str:
    """Compatibility entry point for coordinates. Returns OSRM alternatives without scoring or selection."""
    points = [
        mcp_utils.GeoPoint(name=p.name or "", lat=p.lat, lng=p.lon, source="input")
        for p in (shipment.origin, shipment.destination)
    ]
    response = await mcp_utils.roads(points, include_geometry=include_geometry)
    return mcp_utils.raw_text(response)


if __name__ == "__main__":
    mcp_utils.serve(mcp, "osrm")
