"""Recent road-related headlines and expiring dispatcher reports."""

import asyncio
import os
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Literal
from urllib.parse import urlsplit

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

if __package__:
    from . import mcp_utils
else:  # Direct file launch from MCP clients
    import mcp_utils

mcp = FastMCP("NewsServer")
RSS = os.getenv("NEWS_RSS_URL", "https://indianexpress.com/section/cities/feed/")
GDELT = os.getenv("GDELT_URL", "https://api.gdeltproject.org/api/v2/doc/doc")
MAX_AGE = timedelta(hours=int(os.getenv("NEWS_MAX_AGE_HOURS", "72")))
CACHE_SECONDS = 300
GDELT_REQUEST_SPACING = 5
ROAD_WORDS = {"road", "roads", "traffic", "highway", "expressway", "nh", "flyover", "bridge"}


class Severity(str, Enum):
    NONE = "NONE"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class EventType(str, Enum):
    PROTEST_ROADBLOCK = "PROTEST_ROADBLOCK"
    HIGHWAY_REPAIR = "HIGHWAY_REPAIR"
    ACCIDENT = "ACCIDENT"
    FLOOD = "FLOOD"
    OTHER = "OTHER"


SEVERITY_RANK = {
    Severity.NONE: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}


class Coordinates(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class Disruption(BaseModel):
    id: str
    city: str
    location: str
    event_type: EventType
    severity: Severity
    title: str
    details: str
    coordinates: Coordinates | None = None
    source: Literal["live", "user_reported"]
    reported_at: datetime
    expires_at: datetime | None = None
    publisher: str | None = None
    url: str | None = None
    timestamp_type: Literal["published", "indexed", "reported"] = "reported"
    verified: bool = False


_reports: list[Disruption] = []
_cache = {}
_lock = asyncio.Lock()
_next_query = 0.0


async def _rss_articles():
    content = await mcp_utils.fetch(RSS, {}, raw=True)
    try:
        root = ET.fromstring(content)
    except ET.ParseError as error:
        raise ToolError("The RSS feed returned invalid XML.") from error
    channel = root.find("channel")
    if channel is None:
        raise ToolError("The RSS feed is missing its channel.")
    articles = []
    for item in channel.findall("item"):
        articles.append((item.findtext("title"), item.findtext("link"), item.findtext("pubDate")))
    return articles


async def _gdelt_articles(cities: list[str]):
    global _next_query
    terms = []
    for city in cities:
        name = " ".join(mcp_utils.words(city))
        if name:
            terms.append(f'"{name}"')
    if not terms:
        return []
    places = " OR ".join(terms)
    if len(terms) > 1:
        places = f"({places})"
    params = {
        "query": f"{places} (highway OR road OR traffic OR expressway)",
        "format": "json",
        "mode": "artlist",
        "sort": "datedesc",
        "maxrecords": 75,
        "timespan": f"{int(MAX_AGE.total_seconds() / 3600)}h",
    }
    delay = _next_query - time.monotonic()
    if delay > 0:
        await asyncio.sleep(delay)
    _next_query = time.monotonic() + GDELT_REQUEST_SPACING

    response = await mcp_utils.fetch(GDELT, params)
    if not isinstance(response, dict) or not isinstance(response.get("articles"), list):
        raise ToolError("GDELT returned an incomplete response.")
    articles = []
    for article in response["articles"]:
        if isinstance(article, dict):
            articles.append((article.get("title"), article.get("url"), article.get("seendate")))
    return articles


async def _articles(cities: list[str], source: str):
    # Share one RSS fetch across routes. GDELT searches depend on the cities.
    key = source if source == "RSS" else tuple(sorted(cities))
    async with _lock:
        cached = _cache.get(key)
        if cached:
            expires_at, articles = cached
            if expires_at > time.monotonic():
                return articles
        if source == "RSS":
            articles = await _rss_articles()
        else:
            articles = await _gdelt_articles(cities)
        if len(_cache) >= 128:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (time.monotonic() + CACHE_SECONDS, articles)
        return articles


def _headline(city, title, url, stamp, source, now):
    if not all(isinstance(value, str) and value for value in (title, url, stamp)):
        return None
    title_words = mcp_utils.words(title)
    if ROAD_WORDS.isdisjoint(title_words):
        return None
    city_words = " ".join(mcp_utils.words(city))
    headline_words = " ".join(title_words)
    if not city_words or f" {city_words} " not in f" {headline_words} ":
        return None

    try:
        link = urlsplit(url)
        if link.scheme not in ("http", "https") or not link.hostname:
            return None
        if source == "RSS":
            when = parsedate_to_datetime(stamp)
            date_field = "published_at"
        else:
            when = datetime.fromisoformat(stamp)
            date_field = "indexed_at"
    except (ValueError, OverflowError):
        return None
    if not when.tzinfo or not now - MAX_AGE <= when <= now:
        return None
    return {
        "city": city,
        "title": title,
        "url": url,
        "publisher": link.hostname,
        "source": source,
        date_field: when.isoformat(),
    }


async def _check(cities, min_severity):
    names = mcp_utils.locations(cities)
    headlines = {}
    unavailable_sources = []
    for source in ("RSS", "GDELT"):
        try:
            articles = await _articles(names, source)
        except ToolError:
            unavailable_sources.append(source)
            continue

        checked_at = datetime.now(UTC)
        for title, url, stamp in articles:
            for city in names:
                headline = _headline(city, title, url, stamp, source, checked_at)
                if headline:
                    headlines.setdefault(url, headline)
                    break

    results = list(headlines.values())
    now = datetime.now(UTC)
    _reports[:] = [report for report in _reports if report.expires_at > now]
    city_names = {name.casefold() for name in names}
    for report in _reports:
        if (
            report.city.casefold() in city_names
            and SEVERITY_RANK[report.severity] >= SEVERITY_RANK[min_severity]
        ):
            results.append(report.model_dump(mode="json"))

    status = "ok"
    unavailable_cities = []
    if len(unavailable_sources) == 2:
        status = "unavailable"
        unavailable_cities = names
    elif unavailable_sources:
        status = "partial"

    return {
        "status": status,
        "source": "RSS + GDELT + user reports",
        "sources_unavailable": unavailable_sources,
        "cities_checked": names,
        "cities_unavailable": unavailable_cities,
        "disruptions": results,
    }


@mcp.tool(output_schema=None)
async def check_route_disruptions(cities: list[str], min_severity: Severity = Severity.LOW) -> str:
    """Return source records. Severity filtering applies only to manual reports."""
    return mcp_utils.raw_text(await _check(cities, min_severity))


@mcp.tool(output_schema=None)
async def get_traffic_news(city: str, min_severity: Severity = Severity.LOW) -> str:
    """Return news records and provider availability. Only manual reports have severity."""
    return mcp_utils.raw_text(await _check([city], min_severity))


@mcp.tool(output_schema=None)
async def get_traffic_news_summary(city: str) -> str:
    """Compatibility alias returning source records."""
    return mcp_utils.raw_text(await _check([city], Severity.LOW))


@mcp.tool(output_schema=None)
async def report_disruption(
    city: str,
    event_type: EventType,
    severity: Severity,
    details: str,
    lat: float | None = None,
    lng: float | None = None,
    ttl_hours: float = 12,
) -> str:
    """Store an unverified report in memory for up to seven days."""
    city = mcp_utils.clean(city)
    if (
        (lat is None) != (lng is None)
        or not 0 < ttl_hours <= 168
        or not 1 <= len(details.strip()) <= 2000
    ):
        raise ToolError("Provide details, paired coordinates if known, and a TTL of 0–168 hours.")
    now = datetime.now(UTC)
    report = Disruption(
        id=uuid.uuid4().hex,
        city=city,
        location=city,
        title=details[:100],
        details=details,
        coordinates=Coordinates(lat=lat, lng=lng) if lat is not None else None,
        source="user_reported",
        event_type=event_type,
        severity=severity,
        reported_at=now,
        expires_at=now + timedelta(hours=ttl_hours),
    )
    _reports.append(report)
    return mcp_utils.raw_text(report)


if __name__ == "__main__":
    mcp_utils.serve(mcp, "news")
