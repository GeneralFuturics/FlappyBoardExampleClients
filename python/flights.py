#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "Pillow",
# ]
# ///
"""
flights — Display a flight departures board on FlappyBoard.

Shows airline logo (image cell), flight number, destination, time, and status.
Airline logos are uploaded to the board's image library and referenced by IATA
code in each row's image cell.

Uses the AviationStack API (aviationstack.com) for live departures — free tier
provides 500 requests/month with real-time scheduled and active flights.
Get a free API key at https://aviationstack.com/signup/free

Set AVIATIONSTACK_KEY in your environment or pass --api-key.

For testing without an API key, use --mock to generate sample flight data.

Logos can be uploaded from a directory of PNG files named <IATA_CODE>.png,
or generated automatically as colour-coded placeholders (default behaviour).

Usage:
  flights.py PHL                             # IATA airport code
  flights.py JFK --count 8
  flights.py --mock                          # fake data, no API key needed
  flights.py LAX --loop --interval 60
  flights.py JFK --upload-logos ./logos/     # upload PNGs from directory
"""

import argparse
import base64
import concurrent.futures
import http.client
import io
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).parent))
from flappyboard import make_request, load_config as _load_board_config, BoardError, DEFAULT_CONFIG_PATH, run_on_boards, color_tag
AVIATIONSTACK_HOST = "api.aviationstack.com"

# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Airline metadata: IATA code → (display name, background colour, text colour)
# ---------------------------------------------------------------------------

AIRLINES: dict[str, tuple[str, str, str]] = {
    # BLANK must be first — it is used as the starting point for first-display flip animations,
    # so snapping to charset[0] gives a 1-step flip to any target rather than a full cycle.
    "BLANK": ("",       "#E8E8E8", "#E8E8E8"),
    "AA": ("AMERICAN",  "#C8102E", "#FFFFFF"),
    "AS": ("ALASKA",    "#00507F", "#FFFFFF"),
    "B6": ("JETBLUE",   "#003876", "#FFFFFF"),
    "DL": ("DELTA",     "#E61F26", "#FFFFFF"),
    "F9": ("FRONTIER",  "#00A852", "#FFFFFF"),
    "G4": ("ALLEGNT",   "#003057", "#FFFFFF"),
    "NK": ("SPIRIT",    "#FFD700", "#000000"),
    "UA": ("UNITED",    "#003087", "#FFFFFF"),
    "WN": ("SWTHWST",   "#304CB2", "#FFFFFF"),
    "MX": ("MEXICANA",  "#00529B", "#FFFFFF"),
    "AM": ("AEROMEX",   "#003087", "#FFFFFF"),
    "AC": ("AIR CAN",   "#E31837", "#FFFFFF"),
    "BA": ("BRIT AIR",  "#002157", "#FFFFFF"),
    "LH": ("LUFTHNSA",  "#05164D", "#FFD700"),
    "AF": ("AIR FRA",   "#002157", "#FFFFFF"),
}

# ---------------------------------------------------------------------------
# Column layout
# ---------------------------------------------------------------------------

COL_LOGO   = 2   # image cell — shows airline logo keyed by IATA code
COL_GAP    = 1
COL_FLIGHT = 6   # e.g. "AA 123"
COL_DEST   = 12  # destination city/airport
COL_TIME   = 4   # "HHMM"
COL_STATUS = 6   # "ONTME" / "DLY+15" / "CNCLD"

FLIGHT_COLUMNS = [
    {"width": COL_LOGO,   "type": "image", "charset_override": list(AIRLINES.keys())},
    {"width": COL_GAP,    "type": "gap"},
    {"width": COL_FLIGHT, "type": "text"},
    {"width": COL_GAP,    "type": "gap"},
    {"width": COL_DEST,   "type": "text"},
    {"width": COL_GAP,    "type": "gap"},
    {"width": COL_TIME,   "type": "text", "horizontal_alignment_override": "right",
     "charset_override": ["0","1","2","3","4","5","6","7","8","9","A","B","C","D",
                          "E","F","G","H","I","J","K","L","M","N","O","P","Q","R",
                          "S","T","U","V","W","X","Y","Z"," ",":"]},
    {"width": COL_GAP,    "type": "gap"},
    {"width": COL_STATUS, "type": "text"},
]


_AIRPORT_SUFFIXES = (
    " INTERNATIONAL AIRPORT", " INTERNATIONAL",
    " REGIONAL AIRPORT", " REGIONAL",
    " MUNICIPAL AIRPORT", " MUNICIPAL",
    " EXECUTIVE AIRPORT", " EXECUTIVE",
    " AIRPORT",
)


def _fit(text: str, width: int) -> str:
    """Truncate text to fit within width."""
    text = text.upper()
    return text[:width]


def _fit_airport(name: str, width: int) -> str:
    """Strip common airport suffixes then fit within width."""
    s = name.upper()
    for suffix in _AIRPORT_SUFFIXES:
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            break
    return _fit(s, width)


def _format_time(time_str: str) -> str:
    """Format HHMM as HH<super>MM</super> to superscript the minutes."""
    if len(time_str) == 4 and time_str.isdigit():
        return f"{time_str[:2]}<super>{time_str[2:]}</super>"
    return time_str


def _status_color_and_text(flight_status: str, delay_mins: int | None) -> tuple[str, str]:
    """Map AviationStack flight_status + delay to a display colour and short label."""
    s = flight_status.lower()
    if s == "cancelled":
        return "red", "CNCLD"
    if s == "diverted":
        return "orange", "DIVRT"
    if s in ("incident",):
        return "red", "INCDT"
    if s == "landed":
        return "gray", "LANDG"
    if s == "active":
        if delay_mins and delay_mins > 0:
            return "orange", f"+{delay_mins}M"
        return "cyan", "ENRTE"
    # scheduled
    if delay_mins and delay_mins > 0:
        return "orange", f"+{delay_mins}M"
    return "green", "ONTIME"


# ---------------------------------------------------------------------------
# Logo fetching (avs.io) and generation (Pillow fallback)
# ---------------------------------------------------------------------------

def fetch_logo_avs(iata: str, size: int = 200) -> bytes | None:
    """
    Download an airline logo PNG from pics.avs.io by IATA code, trim it to the
    content bounding box with a small margin, and return a transparent RGBA PNG.
    The board handles scaling and background fill via the background_color field.
    Returns PNG bytes, or None if the airline isn't found (404) or on any error.
    """
    import urllib.request
    import urllib.error
    path = f"/{size}/{size}/{iata.upper()}.png"
    try:
        with urllib.request.urlopen(f"https://pics.avs.io{path}", timeout=10) as resp:
            if resp.status != 200:
                return None
            raw = resp.read()
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"  avs.io fetch failed ({iata}, HTTP {e.code})", file=sys.stderr)
        return None
    except Exception as e:
        print(f"  avs.io fetch failed ({iata}): {e}", file=sys.stderr)
        return None

    logo = Image.open(io.BytesIO(raw)).convert("RGBA")

    # Crop to the tight content bounding box, then add a 10% margin on each
    # side so content fills ~83% of the output square. The board uses fit-within
    # scaling so the full image (including this margin) is always contained in
    # the cell span; the margin becomes padding inside the background-color fill.
    bbox = logo.split()[3].getbbox()
    if bbox:
        cropped = logo.crop(bbox)
        cw, ch = cropped.size
        margin = round(max(cw, ch) * 0.10)
        canvas = Image.new("RGBA", (cw + 2 * margin, ch + 2 * margin), (0, 0, 0, 0))
        canvas.paste(cropped, (margin, margin), mask=cropped.split()[3])
        logo = canvas

    out = io.BytesIO()
    logo.save(out, format="PNG")
    return out.getvalue()


def generate_logo(iata: str, bg_color: str, text_color: str, size: int = 128) -> bytes:
    """
    Generate a simple coloured square PNG with the IATA code as text.
    Returns PNG bytes.
    """
    img = Image.new("RGB", (size, size), bg_color)
    draw = ImageDraw.Draw(img)

    # Use a reasonably large built-in font
    try:
        font = ImageFont.load_default(size=size // 4)
    except TypeError:
        # Older Pillow versions don't accept size=
        font = ImageFont.load_default()

    text = iata[:3]
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = (size - tw) // 2
    y = (size - th) // 2
    draw.text((x, y), text, fill=text_color, font=font)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def get_board_labels(board: dict) -> set[str]:
    """Returns the set of image labels already on a board (empty on error)."""
    try:
        status, resp = make_request(
            board["url"], "GET", "/v1/images", board["token"],
            fingerprint=board.get("fingerprint"),
        )
        if status == 200 and isinstance(resp, dict):
            return {lbl.upper() for lbl in resp.get("labels", [])}
    except BoardError:
        pass
    return set()


def ensure_logos(boards: list[dict], logos_dir: Path | None = None, force: bool = False) -> None:
    """
    Upload any airline logos that are missing from the board.
    Uses PNG files from logos_dir if provided, otherwise tries avs.io then falls back to placeholders.
    Pass force=True to re-upload even logos that already exist on the board.
    """
    for board in boards:
        existing = set() if force else get_board_labels(board)
        if logos_dir:
            pngs = list(logos_dir.glob("*.png")) + list(logos_dir.glob("*.PNG"))
            for png_path in sorted(pngs):
                label = png_path.stem.upper()
                if label not in existing:
                    data = png_path.read_bytes()
                    _upload_image([board], label, base64.b64encode(data).decode())
        else:
            for iata, (_, bg, fg) in AIRLINES.items():
                if iata == "BLANK":
                    continue  # no image uploaded — board renders empty cell background
                if iata not in existing:
                    data = fetch_logo_avs(iata)
                    if data is None:
                        print(f"  avs.io: no logo for {iata}, using placeholder", file=sys.stderr)
                        data = generate_logo(iata, bg, fg)
                    _upload_image([board], iata, base64.b64encode(data).decode(), background_color="#F0F0F0")


def upload_logos_from_dir(boards: list[dict], logos_dir: Path) -> None:
    """Upload PNG files from a directory. Filename (without extension) is used as label."""
    pngs = list(logos_dir.glob("*.png")) + list(logos_dir.glob("*.PNG"))
    if not pngs:
        print(f"No PNG files found in {logos_dir}", file=sys.stderr)
        return

    for png_path in sorted(pngs):
        label = png_path.stem.upper()
        data = png_path.read_bytes()
        b64 = base64.b64encode(data).decode()
        _upload_image(boards, label, b64)


def upload_generated_logos(boards: list[dict]) -> None:
    """Upload logos for all known airlines (avs.io first, placeholder fallback)."""
    for iata, (_, bg, fg) in AIRLINES.items():
        if iata == "BLANK":
            continue  # no image uploaded — board renders empty cell background
        data = fetch_logo_avs(iata)
        if data is None:
            print(f"  avs.io: no logo for {iata}, using placeholder", file=sys.stderr)
            data = generate_logo(iata, bg, fg)
        b64 = base64.b64encode(data).decode()
        _upload_image(boards, iata, b64, background_color="#F0F0F0")


def _upload_image(boards: list[dict], label: str, b64: str, background_color: str | None = None) -> None:
    payload: dict = {"label": label, "image": b64}
    if background_color:
        payload["background_color"] = background_color

    def _upload(board: dict, img_payload: dict) -> str:
        status, resp = make_request(
            board["url"], "POST", "/v1/images", board["token"],
            img_payload, board.get("fingerprint"),
        )
        if status != 200:
            msg = resp.get("error", str(resp)) if isinstance(resp, dict) else resp
            raise BoardError(f"logo upload failed ({label}, {status}): {msg}")
        return f"uploaded logo: {label}"

    run_on_boards(boards, _upload, payload)


# ---------------------------------------------------------------------------
# AviationStack API
# ---------------------------------------------------------------------------

def _aviationstack_get(path: str, api_key: str) -> dict:
    # Free tier is HTTP only; paid tiers support HTTPS
    conn = http.client.HTTPConnection(AVIATIONSTACK_HOST, timeout=15)
    try:
        conn.request("GET", path, headers={"Accept": "application/json",
                                            "User-Agent": "flappyboard-flights/1.0"})
        resp = conn.getresponse()
        body = resp.read()
    finally:
        conn.close()
    if resp.status == 429:
        raise RuntimeError("AviationStack rate limit hit — check your plan limits")
    if resp.status != 200:
        raise RuntimeError(f"AviationStack API returned HTTP {resp.status}")
    data = json.loads(body)
    if "error" in data:
        raise RuntimeError(f"AviationStack error: {data['error'].get('message', data['error'])}")
    return data


def fetch_live_departures(iata_airport: str, count: int, api_key: str) -> list[dict]:
    """
    Fetch upcoming departures from an airport using AviationStack.
    Accepts IATA airport codes (e.g. PHL, JFK, LAX).
    Returns scheduled and active flights sorted by departure time ascending.
    """
    path = (
        f"/v1/flights?access_key={api_key}"
        f"&dep_iata={iata_airport.upper()}"
        f"&limit=100"   # fetch generously; we filter and dedupe client-side
    )
    data = _aviationstack_get(path, api_key)
    flights_raw = data.get("data") or []

    now = datetime.now(timezone.utc)
    results = []
    for f in flights_raw:
        dep   = f.get("departure") or {}
        arr   = f.get("arrival") or {}
        airl  = f.get("airline") or {}
        flt   = f.get("flight") or {}

        dest_iata = (arr.get("iata") or "").upper()
        if not dest_iata:
            continue
        dest_name = (arr.get("airport") or dest_iata).upper()

        airline_iata = (airl.get("iata") or "").upper()
        flight_num   = (flt.get("iata") or "").upper()
        flight_status = (f.get("flight_status") or "scheduled").lower()
        delay_mins   = dep.get("delay")  # int or None

        # Parse scheduled departure time; skip flights already in the past.
        # For delayed flights, use the effective (scheduled + delay) time so
        # that a flight delayed into the future is retained.
        sched_str = dep.get("scheduled") or dep.get("estimated") or ""
        try:
            sched_dt = datetime.fromisoformat(sched_str)
            if sched_dt.tzinfo is None:
                sched_dt = sched_dt.replace(tzinfo=timezone.utc)
            effective_dt = sched_dt + timedelta(minutes=delay_mins) if delay_mins else sched_dt
            if effective_dt < now:
                continue
            tz_str = dep.get("timezone") or ""
            try:
                local_dt = sched_dt.astimezone(ZoneInfo(tz_str)) if tz_str else sched_dt
            except (ZoneInfoNotFoundError, KeyError):
                local_dt = sched_dt
            time_str = local_dt.strftime("%H%M")
            sort_key = effective_dt.timestamp()
        except (ValueError, TypeError):
            time_str = "????"
            sort_key = 0.0

        results.append({
            "iata":         airline_iata,
            "flight_num":   flight_num[:COL_FLIGHT],
            "destination":  dest_name,
            "time":         time_str,
            "flight_status": flight_status,
            "delay_mins":   delay_mins,
            "sort_key":     sort_key,
        })

    results.sort(key=lambda x: x["sort_key"])
    return results


# ---------------------------------------------------------------------------
# Mock data
# ---------------------------------------------------------------------------

MOCK_FLIGHTS = [
    {"iata": "AA", "flight_num": "AA101",  "destination": "NEW YORK",      "time": "0830", "flight_status": "scheduled",  "delay_mins": None},
    {"iata": "UA", "flight_num": "UA432",  "destination": "CHICAGO",       "time": "0845", "flight_status": "scheduled",  "delay_mins": None},
    {"iata": "DL", "flight_num": "DL876",  "destination": "ATLANTA",       "time": "0900", "flight_status": "scheduled",  "delay_mins": 15},
    {"iata": "B6", "flight_num": "B6215",  "destination": "BOSTON",        "time": "0915", "flight_status": "active",     "delay_mins": None},
    {"iata": "WN", "flight_num": "WN1203", "destination": "LAS VEGAS",     "time": "0930", "flight_status": "scheduled",  "delay_mins": None},
    {"iata": "AS", "flight_num": "AS349",  "destination": "SEATTLE",       "time": "0945", "flight_status": "cancelled",  "delay_mins": None},
    {"iata": "NK", "flight_num": "NK702",  "destination": "ORLANDO",       "time": "1000", "flight_status": "scheduled",  "delay_mins": 42},
    {"iata": "F9", "flight_num": "F91100", "destination": "DENVER",        "time": "1015", "flight_status": "scheduled",  "delay_mins": None},
    {"iata": "UA", "flight_num": "UA555",  "destination": "SAN JOSE",      "time": "1030", "flight_status": "active",     "delay_mins": None},
    {"iata": "AA", "flight_num": "AA712",  "destination": "DALLAS",        "time": "1100", "flight_status": "scheduled",  "delay_mins": None},
]


def fetch_mock_departures(count: int) -> list[dict]:
    return list(MOCK_FLIGHTS)


def dedupe_flights(flights: list[dict]) -> list[dict]:
    """
    Remove shared/codeshare flights: if multiple flights share the same
    destination and departure time, keep one — preferring a flight whose
    airline has a known logo.
    """
    seen: dict[tuple, dict] = {}
    for f in flights:
        key = (f.get("destination", ""), f.get("time", ""))
        if key not in seen:
            seen[key] = f
        else:
            # Prefer the entry with a known logo
            current_has_logo = seen[key].get("iata", "") in AIRLINES
            new_has_logo     = f.get("iata", "") in AIRLINES
            if new_has_logo and not current_has_logo:
                seen[key] = f
    # Preserve original sort order
    order = {id(f): i for i, f in enumerate(flights)}
    return sorted(seen.values(), key=lambda f: order[id(f)])


# ---------------------------------------------------------------------------
# Board push helpers
# ---------------------------------------------------------------------------

def push_column_config(boards: list[dict]) -> list[dict]:
    """Push column config to all boards. Returns only the boards that were reachable."""
    payload = {
        "board": {
            "body": {
                "columns": FLIGHT_COLUMNS,
            }
        }
    }

    reachable: list[dict] = []
    import threading
    lock = threading.Lock()

    def _send(board):
        try:
            status, resp = make_request(
                board["url"], "PUT", "/v1/config", board["token"],
                payload, board.get("fingerprint"),
            )
            if status not in (200, 202):
                msg = resp.get("error", str(resp)) if isinstance(resp, dict) else resp
                print(f"warning: config push failed ({status}): {msg}", file=sys.stderr)
            with lock:
                reachable.append(board)
        except BoardError as e:
            print(f"error: {board['url']} unreachable — {e}", file=sys.stderr)

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(boards)) as ex:
        list(ex.map(_send, boards))

    return reachable


def send_flights_message(boards: list[dict], airport: str, flights: list[dict]) -> None:
    items = [[
        {"text": "BLANK"},                                      # logo (blank header)
        {"text": f"<color='cyan'>{airport[:COL_FLIGHT]}</color>"},
        {"text": "DESTINATION"},
        {"text": "TIME"},
        {"text": "STATUS"},
    ]]

    if not flights:
        items.append([
            {"text": "BLANK"},
            {"text": "NO DATA"},
            {"text": ""},
            {"text": ""},
            {"text": ""},
        ])
    else:
        for f in flights:
            status_color, status_text = _status_color_and_text(
                f.get("flight_status", "scheduled"), f.get("delay_mins")
            )
            items.append([
                {"text": f.get("iata", "BLANK") if f.get("iata", "") in AIRLINES else "BLANK"},
                {"text": _fit(f.get("flight_num", ""), COL_FLIGHT)},
                {"text": _fit_airport(f.get("destination", ""), COL_DEST)},
                {"text": _format_time(f.get("time", ""))},
                {"text": color_tag(status_color, _fit(status_text, COL_STATUS))},
            ])

    payload = {
        "message": {
            "rows": {
                "items": items,
                "vertical_alignment": "top",
            }
        }
    }

    def _send(board: dict, msg_payload: dict) -> str:
        status, resp = make_request(
            board["url"], "POST", "/v1/message", board["token"],
            msg_payload, board.get("fingerprint"),
        )
        if status not in (200, 202):
            msg = resp.get("error", str(resp)) if isinstance(resp, dict) else resp
            raise BoardError(f"message send failed ({status}): {msg}")
        if isinstance(resp, dict):
            for w in resp.get("warnings", []):
                print(f"  warning: {w}", file=sys.stderr)
        return ""

    run_on_boards(boards, _send, payload)


# ---------------------------------------------------------------------------
# Change detection
# ---------------------------------------------------------------------------

def _flights_changed(prev: list[dict] | None, current: list[dict]) -> bool:
    if prev is None:
        return True
    def _key(f: dict) -> tuple:
        return (f.get("flight_num"), f.get("destination"), f.get("time"), f.get("status"))
    return [_key(f) for f in prev] != [_key(f) for f in current]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Display a flight departures board on FlappyBoard.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  flights.py PHL                     # Philadelphia (IATA code)
  flights.py JFK --count 8
  flights.py --mock                   # fake data, no API key needed
  flights.py LAX --loop --interval 60
  flights.py SFO --upload-logos ./logos/  # upload PNGs, then show departures

note:
  Requires a free AviationStack API key: https://aviationstack.com/signup/free
  Set AVIATIONSTACK_KEY in your environment or pass --api-key.
  Free tier: 500 requests/month, HTTP only, scheduled flights.
        """,
    )

    parser.add_argument(
        "airport",
        nargs="?",
        metavar="IATA",
        help="IATA airport code (e.g. PHL, JFK, LAX)",
    )
    parser.add_argument(
        "--api-key",
        metavar="KEY",
        default=os.environ.get("AVIATIONSTACK_KEY", ""),
        help="AviationStack API key (or set AVIATIONSTACK_KEY env var)",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use built-in fake flight data instead of live API",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=14,
        metavar="N",
        help="Number of flights to display (default: 14)",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Poll continuously; only update when data changes",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=120,
        metavar="SECS",
        help="Poll interval in seconds when --loop is used (default: 120)",
    )
    parser.add_argument(
        "--generate-logos",
        action="store_true",
        help="Generate and upload placeholder airline logos, then exit",
    )
    parser.add_argument(
        "--upload-logos",
        metavar="DIR",
        help="Upload PNG files from DIR as airline logos (filename = IATA code), then continue",
    )
    parser.add_argument(
        "--refresh-logos",
        action="store_true",
        help="Re-upload all logos (ignores already-uploaded labels), useful after switching logo source",
    )

    args = parser.parse_args()

    if not args.mock and not args.airport and not args.generate_logos:
        parser.error("IATA airport code required (or use --mock / --generate-logos)")
    if not args.mock and args.airport and not args.api_key:
        parser.error("--api-key (or AVIATIONSTACK_KEY env var) is required for live data")

    boards = _load_board_config(DEFAULT_CONFIG_PATH)

    # Determine logo source
    logos_dir: Path | None = None
    if args.upload_logos:
        logos_dir = Path(args.upload_logos)
        if not logos_dir.is_dir():
            sys.exit(f"error: {logos_dir} is not a directory")

    if args.generate_logos:
        # Explicit one-shot logo upload, then exit (unless airport also given)
        print("Uploading logos (avs.io with placeholder fallback)…", file=sys.stderr)
        boards = push_column_config(boards)
        if not boards:
            sys.exit("error: no boards reachable")
        upload_generated_logos(boards)
        print("Done.", file=sys.stderr)
        if not args.airport and not args.mock:
            return

    # Push config and ensure logos are present before sending any messages
    boards = push_column_config(boards)
    if not boards:
        sys.exit("error: no boards reachable")
    print("Ensuring logos are uploaded…", file=sys.stderr)
    ensure_logos(boards, logos_dir, force=args.refresh_logos)

    airport_label = args.airport or "DEMO"
    prev_flights: list[dict] | None = None

    while True:
        try:
            if args.mock:
                flights = fetch_mock_departures(args.count)
            else:
                flights = fetch_live_departures(args.airport, args.count, args.api_key)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            if not args.loop:
                sys.exit(1)
            time.sleep(args.interval)
            continue

        flights = dedupe_flights(flights)[:args.count]

        if _flights_changed(prev_flights, flights):
            print(
                f"Displaying: {airport_label} — {len(flights)} flight(s)",
                file=sys.stderr,
            )
            send_flights_message(boards, airport_label, flights)
            prev_flights = flights

        if not args.loop:
            break

        time.sleep(args.interval)


if __name__ == "__main__":
    main()
