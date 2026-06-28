#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "anthropic",
# ]
# ///
"""
trains — Fetch upcoming Amtrak departures for a station and display on a FlappyBoard.

Uses the Amtraker API (api.amtraker.com) — a public Amtrak real-time tracking
proxy, no API key or account required. Fetches all active trains and filters to
those with upcoming stops at the requested station.

Column layout is pushed to the board on every run before sending departure data.
The board is configured with three text columns (time | destination | status)
separated by single-character gap columns.

In --loop mode, re-fetches on a timer and only sends an update when the
departure list changes.

Usage:
  trains.py "New York Penn Station"
  trains.py NYP                          # Amtrak station code
  trains.py "Chicago Union Station" --count 6
  trains.py BOS --loop --interval 120
  trains.py --list-stations              # print all station codes and names
"""

import argparse
import http.client
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Shared board connection utilities — same make_request used by flappyboard.py
sys.path.insert(0, str(Path(__file__).parent))
from flappyboard import make_request, load_config as _load_board_config, BoardError, DEFAULT_CONFIG_PATH, DEFAULT_MODEL, run_on_boards, color_tag

AMTRAKER_HOST = "api.amtraker.com"

# Column widths for the train departure board layout:
#   [time] [gap] [destination] [gap] [status]
COL_TIME   = 4    # "HH" + superscript "MM"
COL_GAP    = 1
COL_DEST   = 17   # destination name
COL_STATUS = 7    # "ON TIME" / "+XXM" / "DEPARTED"

TRAIN_COLUMNS = [
    {"width": COL_TIME,   "type": "text", "horizontal_alignment_override": "right",
     "charset_override": ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9"]},
    {"width": COL_GAP,    "type": "gap"},
    {"width": COL_DEST,   "type": "text"},
    {"width": COL_GAP,    "type": "gap"},
    {"width": COL_STATUS, "type": "text"},
]


# ---------------------------------------------------------------------------
# Amtraker API  (api.amtraker.com/v3)
# ---------------------------------------------------------------------------

def _amtrak_get(path: str) -> dict | list:
    conn = http.client.HTTPSConnection(AMTRAKER_HOST, timeout=15)
    try:
        conn.request("GET", path, headers={
            "User-Agent": "flappyboard-trains/1.0",
            "Accept": "application/json",
        })
        resp = conn.getresponse()
        body = resp.read()
    finally:
        conn.close()
    if resp.status != 200:
        raise RuntimeError(f"HTTP {resp.status} from Amtraker API: {path}")
    return json.loads(body)


def fetch_stations() -> dict[str, dict]:
    """Return {CODE: station_dict} for all Amtrak stations."""
    data = _amtrak_get("/v3/stations")
    return {code.upper(): info for code, info in data.items()}


def find_station(query: str, stations: dict[str, dict]) -> dict:
    """Resolve a station code or name substring to a station dict."""
    upper = query.strip().upper()

    if upper in stations:
        return stations[upper]

    matches = [
        s for s in stations.values()
        if upper in s.get("name", "").upper() or upper in s.get("city", "").upper()
    ]
    if not matches:
        raise RuntimeError(
            f"No Amtrak station found for {query!r}.\n"
            "Use --list-stations to see all available stations."
        )

    matches.sort(key=lambda s: len(s.get("name", "")))
    if len(matches) > 1:
        tops = ", ".join(
            f"{s.get('code', '?')} ({s.get('name', '?')})" for s in matches[:5]
        )
        print(f"Multiple matches: {tops}", file=sys.stderr)

    chosen = matches[0]
    print(
        f"Using: {chosen.get('name', chosen.get('code'))} [{chosen.get('code')}]",
        file=sys.stderr,
    )
    return chosen


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def fetch_departures(station_code: str, count: int) -> list[dict]:
    """
    Fetch upcoming Amtrak departures from a station.

    Returns up to `count` dicts with keys:
      sort_key, time, destination, route_name, train_num, status
    """
    trains_data = _amtrak_get("/v3/trains")
    now = datetime.now(timezone.utc)
    window_end = now + timedelta(hours=12)

    results: list[dict] = []

    for _num, train_list in trains_data.items():
        for train in (train_list if isinstance(train_list, list) else [train_list]):
            train_state = train.get("trainState", "")
            if train_state == "Completed":
                continue

            route_name = train.get("routeName", "").upper()
            train_num  = str(train.get("trainNum", "")).strip()
            dest_code  = train.get("destCode", "").upper()

            # Skip inbound trains terminating at this station
            if dest_code == station_code:
                continue

            stops = train.get("stations", [])
            for stop in stops:
                if stop.get("code", "").upper() != station_code:
                    continue

                # Skip bus substitution stops
                if stop.get("bus"):
                    break

                sched_dep = _parse_dt(stop.get("schDep"))
                if sched_dep is None:
                    break  # terminal stop, no departure

                # Already departed (actual dep recorded >2 min ago)
                act_dep = _parse_dt(stop.get("dep"))
                if stop.get("status") == "Departed" and act_dep and act_dep < now - timedelta(minutes=2):
                    break

                # Beyond lookahead window
                if sched_dep > window_end:
                    break

                est_dep = act_dep or sched_dep
                delay_mins = max(0, int((est_dep - sched_dep).total_seconds() / 60))

                raw_status = stop.get("status", "")
                if raw_status == "Departed":
                    status = "DEPARTED"
                elif delay_mins > 5:
                    status = f"+{delay_mins}M"
                else:
                    status = "ON TIME"

                # Destination = last stop name, city portion only
                dest_name = dest_code
                if stops:
                    last = stops[-1]
                    dest_name = last.get("name", dest_code).upper()
                    if "," in dest_name:
                        dest_name = dest_name.split(",")[0].strip()

                results.append({
                    "sort_key":    est_dep,
                    "time":        est_dep.astimezone().strftime("%H:%M"),
                    "destination": dest_name,
                    "route_name":  route_name,
                    "train_num":   train_num,
                    "status":      status,
                })
                break  # found our station in this train; move to next

    results.sort(key=lambda d: d["sort_key"])
    return results[:count]


# ---------------------------------------------------------------------------
# Board communication
# ---------------------------------------------------------------------------

def push_column_config(boards: list[dict]) -> None:
    """Push the train column layout to all boards in parallel."""
    config_payload = {
        "board": {
            "body": {
                "columns": TRAIN_COLUMNS,
            }
        }
    }

    def _push(board: dict, payload: dict) -> str:
        status, resp = make_request(
            board["url"], "PUT", "/v1/config", board["token"],
            payload, board.get("fingerprint"),
        )
        if status not in (200, 202):
            msg = resp.get("error", str(resp)) if isinstance(resp, dict) else resp
            raise BoardError(f"config push failed ({status}): {msg}")
        return ""

    run_on_boards(boards, _push, config_payload)


def send_departure_message(
    boards: list[dict],
    station_label: str,
    departures: list[dict],
) -> None:
    """
    Build a structured column message and POST it to all boards.
    Row 0: station header (full-width, single cell).
    Rows 1+: one row per departure with [time, destination, status] cells.
    """
    # Header row: station name in the destination column (column 2), time and status blank
    items: list[list[dict]] = [[
        {"text": ""},
        {"text": station_label.upper(), "alignment": "center"},
        {"text": ""},
    ]]

    if not departures:
        items.append([{"text": "NO DEPARTURES", "alignment": "center"},
                      {"text": ""},
                      {"text": ""}])
    else:
        for dep in departures:
            dest = _fit(dep["destination"], COL_DEST)
            status_text = dep["status"]
            status_color = _status_color(dep["status"])

            row = [
                {"text": _time_cell(dep["time"])},
                {"text": color_tag("white", dest)},
                {"text": color_tag(status_color, status_text)},
            ]
            items.append(row)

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
                # Suppress expected "single cell" warning for the header row
                if "single cell" not in w or "Row 1" not in w:
                    print(f"  warning: {w}", file=sys.stderr)
        return ""

    run_on_boards(boards, _send, payload)


# ---------------------------------------------------------------------------
# LLM destination shortening
# ---------------------------------------------------------------------------

def _time_cell(t: str) -> str:
    """Format HH:MM as full-size hours with superscripted minute digits, no colon."""
    hours, mins = t.split(":")
    return f"{color_tag('cyan', hours)}<super>{color_tag('cyan', mins)}</super>"


def _status_color(status: str) -> str:
    if status == "ON TIME":
        return "green"
    if status == "DEPARTED":
        return "gray"
    if status == "CANCELLED":
        return "red"
    return "orange"  # delay


def _fit(name: str, max_len: int) -> str:
    """Truncate at word boundary to fit within max_len characters."""
    if len(name) <= max_len:
        return name
    truncated = name[:max_len].rsplit(" ", 1)[0]
    return truncated if truncated else name[:max_len]


def shorten_destinations(
    names: list[str],
    api_key: str,
    base_url: str | None = None,
) -> dict[str, str]:
    """
    Ask Claude to shorten Amtrak destination names to fit within COL_DEST chars.
    Returns {original: shortened} for all requested names.
    """
    import anthropic

    prompt = (
        f"Shorten these Amtrak train destination names to {COL_DEST} characters or fewer. "
        "Keep them recognizable. Use standard rail abbreviations where helpful "
        "(ST=STATION, JCT=JUNCTION, CTR=CENTER, etc.). "
        "Return ONLY a JSON object mapping each original name to its shortened version, "
        "with no explanation or markdown.\n\n"
        + json.dumps(names)
    )

    client_kwargs: dict = {"api_key": api_key}
    if base_url:
        client_kwargs["base_url"] = base_url
    client = anthropic.Anthropic(**client_kwargs)

    response = client.messages.create(
        model=DEFAULT_MODEL,
        max_tokens=300,
        messages=[{"role": "user", "content": prompt}],
    )
    text = response.content[0].text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
    return json.loads(text)


def fit_destinations(
    departures: list[dict],
    api_key: str = "",
    base_url: str | None = None,
) -> list[dict]:
    """
    Return departures with destinations shortened to COL_DEST characters.
    Uses Claude when ANTHROPIC_API_KEY is set; falls back to word-boundary truncation.
    """
    if not departures:
        return departures

    too_long = list({d["destination"] for d in departures if len(d["destination"]) > COL_DEST})
    if not too_long:
        return departures

    shortened: dict[str, str] = {}
    if api_key:
        try:
            shortened = shorten_destinations(too_long, api_key, base_url)
            print(f"Shortened {len(shortened)} destination(s)", file=sys.stderr)
        except Exception as e:
            print(f"warning: LLM shortening failed ({e}), truncating instead", file=sys.stderr)

    result = []
    for dep in departures:
        orig = dep["destination"]
        if orig in shortened:
            dep = {**dep, "destination": shortened[orig]}
        elif len(orig) > COL_DEST:
            dep = {**dep, "destination": _fit(orig, COL_DEST)}
        result.append(dep)
    return result


# ---------------------------------------------------------------------------
# Change detection
# ---------------------------------------------------------------------------

def _departures_changed(prev: list[dict] | None, current: list[dict]) -> bool:
    if prev is None:
        return True
    def _key(d: dict) -> tuple:
        return (d["time"], d["destination"], d["train_num"], d["status"])
    return [_key(d) for d in prev] != [_key(d) for d in current]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch upcoming Amtrak departures and display on FlappyBoard.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  trains.py NYP                          # New York Penn Station by code
  trains.py "New York Penn Station"      # or by name
  trains.py "Chicago Union Station" --count 6
  trains.py BOS --loop --interval 120
  trains.py --list-stations | grep -i seattle

note:
  Only trains that Amtrak's tracking system considers active or pre-departure
  are shown (typically the current day's services).
        """,
    )

    parser.add_argument(
        "station",
        nargs="?",
        metavar="STATION",
        help="Station name or Amtrak code (e.g. NYP, \"Chicago Union Station\")",
    )
    parser.add_argument(
        "--list-stations",
        action="store_true",
        help="Print all Amtrak station codes and names, then exit",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=8,
        metavar="N",
        help="Max upcoming departures to show (default: 8)",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Poll continuously; only send update when departures change",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=120,
        metavar="SECS",
        help="Poll interval when --loop is used (default: 120)",
    )
    parser.add_argument(
        "--base-url",
        metavar="URL",
        help=(
            "Base URL for the Anthropic-compatible API endpoint "
            "(e.g. http://litellm-proxy:4000). "
            "Overrides the ANTHROPIC_BASE_URL env var."
        ),
    )

    args = parser.parse_args()

    if args.list_stations:
        try:
            stations = fetch_stations()
        except RuntimeError as e:
            sys.exit(f"error: {e}")
        for code, s in sorted(stations.items()):
            city = f", {s['city']}" if s.get("city") else ""
            print(f"{code:4s}  {s.get('name', code)}{city}")
        return

    if not args.station:
        parser.error("STATION argument is required (or use --list-stations)")

    try:
        stations = fetch_stations()
        station = find_station(args.station, stations)
    except RuntimeError as e:
        sys.exit(f"error: {e}")

    station_code  = station.get("code", args.station.upper())
    station_label = station.get("name") or station_code

    api_key  = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    base_url = args.base_url or os.environ.get("ANTHROPIC_BASE_URL")

    boards = _load_board_config(DEFAULT_CONFIG_PATH)

    prev_departures: list[dict] | None = None

    while True:
        try:
            departures = fetch_departures(station_code, args.count)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            if not args.loop:
                sys.exit(1)
            time.sleep(args.interval)
            continue

        if _departures_changed(prev_departures, departures):
            display_deps = fit_destinations(departures, api_key, base_url)

            print(
                f"Displaying: {station_label} — {len(departures)} departures",
                file=sys.stderr,
            )

            # Always push column config first so the board layout is correct
            push_column_config(boards)
            send_departure_message(boards, station_label, display_deps)

            prev_departures = departures

        if not args.loop:
            break

        time.sleep(args.interval)


if __name__ == "__main__":
    main()
