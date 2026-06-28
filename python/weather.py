#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""
weather — Fetch current weather for a location and print to stdout.

Uses the free Open-Meteo API (no API key required) with its built-in geocoding
to convert a place name to coordinates, then fetches current conditions and
writes a natural-language summary to stdout.

Pipe the output to layout.py and flappyboard message to display on a board:

  weather.py "New York" | layout.py | flappyboard message
  weather.py "London" --units metric | layout.py | flappyboard message

In --loop mode, re-fetches on a timer and only emits an update when conditions
meaningfully change (temperature shifts ≥1°, or weather code changes).

Usage:
  weather.py "New York"
  weather.py "London" --units metric
  weather.py "Tokyo" --loop --interval 300
  weather.py --lat 48.85 --lon 2.35    # supply coordinates directly

Environment:
  (none required — Open-Meteo is free and unauthenticated)
"""

import argparse
import http.client
import json
import sys
import time
import urllib.parse
from pathlib import Path

GEOCODING_HOST = "geocoding-api.open-meteo.com"
WEATHER_HOST = "api.open-meteo.com"

# WMO Weather Interpretation Codes → short description
# https://open-meteo.com/en/docs#weathervariables
WMO_CODES: dict[int, str] = {
    0:  "CLEAR",
    1:  "MAINLY CLEAR",
    2:  "PARTLY CLOUDY",
    3:  "OVERCAST",
    45: "FOGGY",
    48: "RIME FOG",
    51: "LIGHT DRIZZLE",
    53: "DRIZZLE",
    55: "HEAVY DRIZZLE",
    56: "FREEZING DRIZZLE",
    57: "HVY FREEZING DRZL",
    61: "LIGHT RAIN",
    63: "RAIN",
    65: "HEAVY RAIN",
    66: "FREEZING RAIN",
    67: "HVY FREEZING RAIN",
    71: "LIGHT SNOW",
    73: "SNOW",
    75: "HEAVY SNOW",
    77: "SNOW GRAINS",
    80: "LIGHT SHOWERS",
    81: "SHOWERS",
    82: "HEAVY SHOWERS",
    85: "SNOW SHOWERS",
    86: "HVY SNOW SHOWERS",
    95: "THUNDERSTORM",
    96: "TSTORM + HAIL",
    99: "TSTORM + HVY HAIL",
}


# ---------------------------------------------------------------------------
# Open-Meteo API
# ---------------------------------------------------------------------------

def _get(host: str, path: str) -> dict:
    conn = http.client.HTTPSConnection(host, timeout=10)
    try:
        conn.request("GET", path, headers={"User-Agent": "flappyboard-weather/1.0"})
        resp = conn.getresponse()
        body = resp.read()
    finally:
        conn.close()
    if resp.status != 200:
        raise RuntimeError(f"HTTP {resp.status} from {host}{path}")
    return json.loads(body)


def geocode(location: str) -> tuple[float, float, str]:
    """Return (lat, lon, display_name) for a location string."""
    qs = urllib.parse.urlencode({"name": location, "count": 1, "language": "en", "format": "json"})
    data = _get(GEOCODING_HOST, f"/v1/search?{qs}")
    results = data.get("results")
    if not results:
        raise RuntimeError(f"Location not found: {location!r}")
    r = results[0]
    parts = [r.get("name", "")]
    if r.get("admin1"):
        parts.append(r["admin1"])
    if r.get("country_code"):
        parts.append(r["country_code"].upper())
    return r["latitude"], r["longitude"], ", ".join(p for p in parts if p)


def fetch_weather(lat: float, lon: float, units: str) -> dict:
    """
    Fetch current conditions from Open-Meteo.

    Returns a dict with keys:
      temperature, apparent_temperature, weather_code, wind_speed,
      wind_direction, relative_humidity, is_day, temp_unit, speed_unit
    """
    temp_unit = "fahrenheit" if units == "imperial" else "celsius"
    speed_unit = "mph" if units == "imperial" else "kmh"
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": ",".join([
            "temperature_2m",
            "apparent_temperature",
            "weather_code",
            "wind_speed_10m",
            "wind_direction_10m",
            "relative_humidity_2m",
            "is_day",
        ]),
        "temperature_unit": temp_unit,
        "wind_speed_unit": speed_unit,
        "timezone": "auto",
    }
    qs = urllib.parse.urlencode(params)
    data = _get(WEATHER_HOST, f"/v1/forecast?{qs}")
    current = data.get("current", {})
    return {
        "temperature":          current.get("temperature_2m"),
        "apparent_temperature": current.get("apparent_temperature"),
        "weather_code":         current.get("weather_code", 0),
        "wind_speed":           current.get("wind_speed_10m"),
        "wind_direction":       current.get("wind_direction_10m"),
        "relative_humidity":    current.get("relative_humidity_2m"),
        "is_day":               current.get("is_day", 1),
        "temp_unit":            "°F" if units == "imperial" else "°C",
        "speed_unit":           "mph" if units == "imperial" else "km/h",
    }


# ---------------------------------------------------------------------------
# Wind direction
# ---------------------------------------------------------------------------

def _wind_dir_label(degrees: float | None) -> str:
    if degrees is None:
        return ""
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    idx = round(degrees / 45) % 8
    return dirs[idx]


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def format_weather(location_name: str, wx: dict) -> str:
    """Return a natural-language weather summary for layout.py."""
    code = wx["weather_code"]
    condition = WMO_CODES.get(code, f"CODE {code}")

    temp = wx["temperature"]
    feels = wx["apparent_temperature"]
    unit = wx["temp_unit"]

    wind = wx["wind_speed"]
    wind_dir = _wind_dir_label(wx["wind_direction"])
    speed_unit = wx["speed_unit"]

    humidity = wx["relative_humidity"]

    # Build the summary lines
    line1_parts = [location_name, condition]
    line1 = "  ".join(line1_parts)

    temp_str = f"{temp:.0f}{unit}" if temp is not None else "?"
    feels_str = f"{feels:.0f}{unit}" if feels is not None else "?"
    line2_parts = [f"TEMP {temp_str}", f"FEELS {feels_str}"]

    line3_parts = []
    if wind is not None:
        dir_str = f" {wind_dir}" if wind_dir else ""
        line3_parts.append(f"WIND {wind:.0f} {speed_unit}{dir_str}")
    if humidity is not None:
        line3_parts.append(f"HUMIDITY {humidity:.0f}%")

    lines = [line1, "  ".join(line2_parts)]
    if line3_parts:
        lines.append("  ".join(line3_parts))

    return "\n".join(lines)


def _conditions_changed(prev: dict | None, current: dict) -> bool:
    """Return True if the weather has changed enough to warrant a redisplay."""
    if prev is None:
        return True
    if prev["weather_code"] != current["weather_code"]:
        return True
    if abs((prev["temperature"] or 0) - (current["temperature"] or 0)) >= 1:
        return True
    return False


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch current weather and print to stdout.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  weather.py "New York" | layout.py | flappyboard message
  weather.py "London" --units metric | layout.py | flappyboard message
  weather.py "Tokyo" --loop --interval 300
  weather.py --lat 48.85 --lon 2.35 --location "Paris"
        """,
    )

    loc_group = parser.add_mutually_exclusive_group(required=True)
    loc_group.add_argument(
        "location_name",
        nargs="?",
        metavar="LOCATION",
        help="City or place name to geocode (e.g. \"New York\", \"Tokyo\")",
    )
    loc_group.add_argument(
        "--lat",
        type=float,
        metavar="DEG",
        help="Latitude in decimal degrees (requires --lon)",
    )

    parser.add_argument(
        "--lon",
        type=float,
        metavar="DEG",
        help="Longitude in decimal degrees (requires --lat)",
    )
    parser.add_argument(
        "--location",
        metavar="NAME",
        help="Display name to use when --lat/--lon are supplied",
    )
    parser.add_argument(
        "--units",
        choices=["metric", "imperial"],
        default="imperial",
        help="Temperature/speed units (default: imperial)",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Poll continuously; only send update when conditions change",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=300,
        metavar="SECS",
        help="Poll interval when --loop is used (default: 300)",
    )
    args = parser.parse_args()

    # Validate --lat/--lon pairing
    if args.lat is not None and args.lon is None:
        parser.error("--lat requires --lon")
    if args.lon is not None and args.lat is None:
        parser.error("--lon requires --lat")

    # Resolve coordinates
    if args.lat is not None:
        lat, lon = args.lat, args.lon
        display_name = args.location or f"{lat:.4f}, {lon:.4f}"
    else:
        try:
            lat, lon, display_name = geocode(args.location_name)
        except RuntimeError as e:
            sys.exit(f"Geocoding error: {e}")
        if args.location:
            display_name = args.location

    print(f"Location: {display_name} ({lat:.4f}, {lon:.4f})", file=sys.stderr)

    prev_wx: dict | None = None

    while True:
        try:
            wx = fetch_weather(lat, lon, args.units)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            if not args.loop:
                sys.exit(1)
            time.sleep(args.interval)
            continue

        if _conditions_changed(prev_wx, wx):
            text = format_weather(display_name, wx)
            print(text, flush=True)
            prev_wx = wx

        if not args.loop:
            break

        time.sleep(args.interval)


if __name__ == "__main__":
    main()
