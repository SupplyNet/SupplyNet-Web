"""Match mapped toll nodes to OSRM routes. Prices require a dated, sourced tariff file."""

import json
import os
from datetime import date
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field, HttpUrl, ValidationError

if __package__:
    from . import mcp_utils
else:  # Direct file launch from MCP clients
    import mcp_utils

mcp = FastMCP("TollRAGServer")
OVERPASS = os.getenv("OVERPASS_URL", "https://overpass-api.de/api/interpreter")


class TollAdvisory(BaseModel):
    id: str
    title: str
    city: str
    content: str
    tags: list[str] = Field(default_factory=list)
    osm_node_id: int = Field(gt=0)
    source_url: HttpUrl
    valid_from: date
    valid_until: date
    cost_hcv: int | None = Field(default=None, ge=0)
    rates_rs: dict[str, int] = Field(default_factory=dict)


def _advisories() -> list[TollAdvisory]:
    path = os.getenv("TOLL_DATA_PATH")
    if not path:
        return []
    try:
        contents = Path(path).read_text(encoding="utf-8-sig")
        rows = json.loads(contents)
    except (OSError, ValueError) as error:
        raise ToolError("Could not read the toll tariff JSON file.") from error
    if not isinstance(rows, list):
        raise ToolError("The tariff file must contain a list of records.")

    today = date.today()
    active = []
    seen_nodes = set()
    for row in rows:
        try:
            advisory = TollAdvisory.model_validate(row)
        except ValidationError as error:
            raise ToolError("A tariff record has missing or invalid fields.") from error
        if not advisory.valid_from <= today <= advisory.valid_until:
            continue
        if advisory.osm_node_id in seen_nodes:
            raise ToolError("Multiple active tariffs use the same OSM node.")
        if any(rate < 0 for rate in advisory.rates_rs.values()):
            raise ToolError("Tariff rates cannot be negative.")
        seen_nodes.add(advisory.osm_node_id)
        active.append(advisory)
    return active


def _match_count(hit: tuple[int, TollAdvisory]) -> int:
    count, _ = hit
    return count


def _search(query: str, top_k: int) -> list[TollAdvisory]:
    query_words = set(mcp_utils.words(query))
    if not query_words or len(query) > 300 or not 1 <= top_k <= 25:
        raise ToolError("Provide a search term and request 1–25 hits.")
    advisories = _advisories()
    if not advisories:
        raise ToolError("No current tariff advisories. Configure TOLL_DATA_PATH.")
    hits = []
    for advisory in advisories:
        text = " ".join([advisory.title, advisory.city, advisory.content, *advisory.tags])
        count = len(query_words.intersection(mcp_utils.words(text)))
        if count:
            hits.append((count, advisory))

    hits.sort(key=_match_count, reverse=True)
    return [advisory for _, advisory in hits[:top_k]]


@mcp.tool(output_schema=None)
async def search_toll_advisories(query: str, top_k: int = 3) -> str:
    """Return matching tariff records with their source URLs and validity dates."""
    return mcp_utils.raw_text(_search(query, top_k))


@mcp.tool(output_schema=None)
async def search_toll_advisories_summary(query: str, top_k: int = 3) -> str:
    """Compatibility alias returning the original records."""
    return mcp_utils.raw_text(_search(query, top_k))


async def _booths(bounds: list[float], nodes: list[int]) -> list[dict]:
    if len(bounds) != 4 or not nodes or len(nodes) > 250000:
        raise ToolError("OSRM node IDs and a route bounding box are required.")
    south, west, north, east = bounds
    if (
        not (-90 <= south <= north <= 90 and -180 <= west <= east <= 180)
        or (north - south) * (east - west) > 500
    ):
        raise ToolError("Invalid or oversized route bounds.")
    query = (
        f'[out:json][timeout:12];node["barrier"="toll_booth"]({south},{west},{north},{east});out body;'
    )
    data = await mcp_utils.fetch(OVERPASS, {"data": query})
    if data.get("remark") or not isinstance(data.get("elements"), list):
        raise ToolError("Incomplete Overpass response.")
    booths_by_id = {booth["id"]: booth for booth in data["elements"]}
    matches = []
    for node_id in dict.fromkeys(nodes):
        if node_id in booths_by_id:
            matches.append(booths_by_id[node_id])
    return matches


async def _records(route_cities, vehicle_type, nodes=None, bounds=None):
    mcp_utils.locations(route_cities)
    vehicle = mcp_utils.clean(vehicle_type).lower()
    if (nodes is None) != (bounds is None):
        raise ToolError("Supply both route_nodes and bounds.")
    if nodes is None:
        if len(route_cities) < 2:
            raise ToolError("Provide at least two route locations.")
        points = [await mcp_utils.geocode(city) for city in route_cities]
        response = await mcp_utils.roads(points, alternatives=False)
        road = response["routes"][0]
        nodes = []
        for leg in road["legs"]:
            nodes.extend(leg["annotation"]["nodes"])
        lon, lat = zip(*road["geometry"]["coordinates"])
        bounds = [min(lat), min(lon), max(lat), max(lon)]
    booths = await _booths(bounds, nodes)
    tariffs = {advisory.osm_node_id: advisory for advisory in _advisories()}
    records = []
    for booth in booths:
        tariff = tariffs.get(booth["id"])
        price = None
        tariff_record = None
        if tariff is not None:
            price = tariff.rates_rs.get(vehicle)
            if price is None and vehicle == "hcv":
                price = tariff.cost_hcv
            tariff_record = tariff.model_dump(mode="json")
        records.append(
            {
                "node": booth,
                "tariff": tariff_record,
                "vehicle_type": vehicle,
                "cost_rs": price,
            }
        )
    return records


@mcp.tool(output_schema=None)
async def calculate_toll_cost(
    route_cities: list[str],
    vehicle_type: str = "hcv",
    route_nodes: list[int] | None = None,
    bounds: list[float] | None = None,
) -> str:
    """Return matched OSM nodes and available rates. Empty data does not establish free passage."""
    records = await _records(route_cities, vehicle_type, route_nodes, bounds)
    return mcp_utils.raw_text({"elements": records})


@mcp.tool(output_schema=None)
async def calculate_toll_cost_summary(route_cities: list[str], vehicle_type: str = "hcv") -> str:
    """Compatibility alias returning individual toll records."""
    records = await _records(route_cities, vehicle_type)
    return mcp_utils.raw_text({"elements": records})


@mcp.tool(output_schema=None)
async def compare_toll_routes(
    main_route_cities: list[str], alternate_route_cities: list[str], vehicle_type: str = "hcv"
) -> str:
    """Return records for both inputs without calculating totals or choosing a route."""
    main = await _records(main_route_cities, vehicle_type)
    alternate = await _records(alternate_route_cities, vehicle_type)
    return mcp_utils.raw_text({"main": main, "alternate": alternate})


if __name__ == "__main__":
    mcp_utils.serve(mcp, "toll")
