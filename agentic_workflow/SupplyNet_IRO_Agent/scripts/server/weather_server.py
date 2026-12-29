"""Return Open-Meteo observations and forecasts with provider units and timestamps."""

import os

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

if __package__:
    from . import mcp_utils
else:  # Direct file launch from MCP clients
    import mcp_utils

mcp = FastMCP("WeatherServer")
WEATHER_URL = os.getenv("WEATHER_URL", "https://api.open-meteo.com/v1/forecast")
FIELDS = (
    "temperature_2m",
    "apparent_temperature",
    "precipitation",
    "rain",
    "wind_speed_10m",
    "wind_direction_10m",
    "visibility",
    "weather_code",
)


async def _weather(points: list[mcp_utils.GeoPoint], hours: int = 0):
    if not 0 <= hours <= 48:
        raise ToolError("forecast_hours must be between 0 and 48.")
    requested_fields = ",".join(FIELDS)
    params = {
        "latitude": ",".join(str(p.lat) for p in points),
        "longitude": ",".join(str(p.lng) for p in points),
        "timezone": "UTC",
        "current": requested_fields,
    }
    if hours:
        params.update(hourly=requested_fields, forecast_hours=hours + 1)
    response = await mcp_utils.fetch(WEATHER_URL, params)
    observations = response if isinstance(response, list) else [response]
    if len(observations) != len(points):
        raise ToolError("Incomplete Open-Meteo response.")
    for observation in observations:
        if not isinstance(observation, dict) or "current" not in observation:
            raise ToolError("Open-Meteo response is missing current weather.")
    return observations


@mcp.tool(output_schema=None)
async def get_city_weather(location: str, forecast_hours: int = 0) -> str:
    """Return raw current data and optionally hourly data through the requested horizon."""
    point = await mcp_utils.geocode(location)
    observations = await _weather([point], forecast_hours)
    return mcp_utils.raw_text(observations[0])


@mcp.tool(output_schema=None)
async def get_weather_alerts(location: str) -> str:
    """Return the current measurements for downstream alert evaluation."""
    point = await mcp_utils.geocode(location)
    observations = await _weather([point])
    return mcp_utils.raw_text(observations[0])


@mcp.tool(output_schema=None)
async def check_route_weather_hazards(
    cities: list[str], points: list[mcp_utils.GeoPoint] | None = None
) -> str:
    """Return one Open-Meteo response per input location in request order."""
    mcp_utils.locations(cities)
    if points is None:
        points = [await mcp_utils.geocode(c) for c in cities]
    elif [p.name for p in points] != cities:
        raise ToolError("Match each point to its corresponding city.")
    observations = await _weather(points)
    return mcp_utils.raw_text({"observations": observations})


if __name__ == "__main__":
    mcp_utils.serve(mcp, "weather")
