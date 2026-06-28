#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""
schedule — Display today's schedule on a FlappyBoard.

Reads events from the macOS Calendar app (no API key needed — uses EventKit
via a compiled Swift helper to query whatever calendars you have connected:
iCloud, Google, Exchange, etc.) and sends a formatted schedule to the board.

If you are currently in a meeting the first row shows a prominent indicator.
Upcoming events are listed chronologically.

Usage:
  schedule.py                          # one-shot: today's remaining schedule
  schedule.py --loop                   # re-check every minute; update on change
  schedule.py --interval 60            # loop interval in seconds (default: 60)
  schedule.py --lookahead 8            # hours ahead to include (default: 8)
  schedule.py --calendars "Work,Home"  # restrict to specific calendar names
  schedule.py --stdout                 # print formatted text without sending
  schedule.py --layout                 # pipe through LLM layout before sending

Environment:
  ANTHROPIC_API_KEY   Required for --layout (the default). Set to any non-empty
                      value if using --no-layout.

Note: First run may prompt for Calendar access in System Settings > Privacy.
"""

import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).parent

# ---------------------------------------------------------------------------
# EventKit via Swift — avoids the Calendar.app process (no AppleScript hangs)
# ---------------------------------------------------------------------------
#
# The Swift binary is compiled once and cached in ~/.cache/flappyboard/.
# It accepts one argument: lookahead in seconds.
# Output: one event per line — start_unix|end_unix|title|calendar_name

_SWIFT_SOURCE = r"""
import EventKit
import Foundation

let store = EKEventStore()
let semaphore = DispatchSemaphore(value: 0)

let lookaheadSecs = Double(CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "28800") ?? 28800.0

func printEvents() {
    let now = Date()
    let startOfDay = Calendar.current.startOfDay(for: now)
    let endDate = now.addingTimeInterval(lookaheadSecs)
    let pred = store.predicateForEvents(withStart: startOfDay, end: endDate, calendars: nil)
    let events = store.events(matching: pred).sorted { $0.startDate < $1.startDate }
    for e in events {
        let title = (e.title ?? "")
            .replacingOccurrences(of: "|", with: "/")
            .replacingOccurrences(of: "\n", with: " ")
        let calName = e.calendar?.title ?? ""
        print("\(Int(e.startDate.timeIntervalSince1970))|\(Int(e.endDate.timeIntervalSince1970))|\(title)|\(calName)|\(e.isAllDay ? 1 : 0)")
    }
    semaphore.signal()
}

if #available(macOS 14.0, *) {
    store.requestFullAccessToEvents { granted, _ in
        if !granted { fputs("error: Calendar access denied\n", stderr); semaphore.signal(); return }
        printEvents()
    }
} else {
    store.requestAccess(to: .event) { granted, _ in
        if !granted { fputs("error: Calendar access denied\n", stderr); semaphore.signal(); return }
        printEvents()
    }
}

semaphore.wait()
"""


def _get_fetcher_binary() -> Path:
    """Compile the Swift EventKit helper once; return path to the binary."""
    src_hash = hashlib.sha256(_SWIFT_SOURCE.encode()).hexdigest()[:12]
    cache_dir = Path.home() / ".cache" / "flappyboard"
    cache_dir.mkdir(parents=True, exist_ok=True)
    binary = cache_dir / f"calendar_fetcher_{src_hash}"

    if binary.exists():
        return binary

    print("Compiling calendar helper (one-time)…", file=sys.stderr)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".swift", delete=False) as f:
        f.write(_SWIFT_SOURCE)
        src_path = f.name

    try:
        result = subprocess.run(
            ["swiftc", "-o", str(binary), src_path],
            capture_output=True,
            text=True,
            timeout=120,
        )
    finally:
        os.unlink(src_path)

    if result.returncode != 0:
        raise RuntimeError(f"Swift compilation failed:\n{result.stderr.strip()}")

    binary.chmod(0o755)
    return binary


def fetch_events(lookahead_hours: float, calendar_filter: set[str] | None) -> list[dict]:
    """Return a list of event dicts from EventKit for the next lookahead_hours."""
    binary = _get_fetcher_binary()
    result = subprocess.run(
        [str(binary), str(int(lookahead_hours * 3600))],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        err = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"Calendar fetch failed: {err}")

    events: list[dict] = []
    for line in result.stdout.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("|", 4)
        if len(parts) < 4:
            continue
        start_ts, end_ts, title, cal_name = parts[:4]
        all_day = parts[4].strip() == "1" if len(parts) > 4 else False
        try:
            start = int(start_ts)
            end = int(end_ts)
        except ValueError:
            continue
        if calendar_filter and cal_name not in calendar_filter:
            continue
        events.append({
            "start": start,
            "end": end,
            "title": title.strip(),
            "calendar": cal_name.strip(),
            "all_day": all_day,
        })

    events.sort(key=lambda e: (e["start"], e["title"]))
    return events


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def _fmt_time(ts: int) -> str:
    """Format a Unix timestamp as ' H:MM AM/PM' or 'HH:MM AM/PM' (always 8 chars)."""
    dt = datetime.fromtimestamp(ts)
    return dt.strftime("%I:%M %p").lstrip("0").rjust(8)


def format_schedule(events: list[dict]) -> str:
    """Return a multi-line string suitable for layout.py / flappyboard message."""
    now_ts = int(time.time())

    current: list[dict] = []
    upcoming: list[dict] = []

    for e in events:
        if e["start"] <= now_ts < e["end"] and not e["all_day"]:
            current.append(e)
        elif e["start"] > now_ts:
            upcoming.append(e)

    lines: list[str] = []

    if current:
        m = current[0]
        ends_in_mins = max(0, (m["end"] - now_ts) // 60)
        lines.append(f"<color='red'>IN MEETING: {m['title'].upper()}</color>")
        if ends_in_mins == 0:
            lines.append("<color='red'>ENDING NOW</color>")
        elif ends_in_mins == 1:
            lines.append("<color='red'>ENDS IN 1 MIN</color>")
        else:
            lines.append(f"<color='red'>ENDS IN {ends_in_mins} MINS</color>")
        lines.append("")
    else:
        lines.append("TODAY'S SCHEDULE")

    if upcoming:
        for e in upcoming[:4]:
            lines.append(f"<color='cyan'>{_fmt_time(e['start'])}</color>  {e['title'].upper()}")
    elif not current:
        lines.append("NO UPCOMING EVENTS")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------

def send_to_display(text: str, use_layout: bool) -> int:
    layout_script = HERE / "layout.py"
    flappyboard_script = HERE / "flappyboard.py"

    for script in (layout_script, flappyboard_script):
        if not script.exists():
            print(f"error: {script.name} not found at {script}", file=sys.stderr)
            return 1

    if use_layout:
        layout_proc = subprocess.run(
            ["uv", "run", "--script", str(layout_script)],
            input=text,
            capture_output=True,
            text=True,
        )
        if layout_proc.returncode != 0:
            print(f"layout.py failed:\n{layout_proc.stderr.strip()}", file=sys.stderr)
            return layout_proc.returncode
        formatted = layout_proc.stdout
    else:
        formatted = text

    flappyboard_proc = subprocess.run(
        ["uv", "run", "--script", str(flappyboard_script), "message"],
        input=formatted,
        capture_output=True,
        text=True,
    )
    if flappyboard_proc.returncode != 0:
        print(f"flappyboard.py failed:\n{flappyboard_proc.stderr.strip()}", file=sys.stderr)
    return flappyboard_proc.returncode


# ---------------------------------------------------------------------------
# Change detection
# ---------------------------------------------------------------------------

def _schedule_key(events: list[dict], now_ts: int) -> tuple:
    """Return a hashable key capturing the 'interesting' state of the schedule."""
    in_meeting = tuple(
        (e["title"], e["end"])
        for e in events
        if e["start"] <= now_ts < e["end"] and not e["all_day"]
    )
    upcoming = tuple(
        (e["title"], e["start"])
        for e in events
        if e["start"] > now_ts
    )
    return (in_meeting, upcoming)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Display today's calendar schedule on FlappyBoard.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  calendar.py                          # one-shot
  calendar.py --loop                   # update every minute
  calendar.py --calendars "Work,Home"  # only those calendars
  calendar.py --lookahead 4            # next 4 hours only
  calendar.py --stdout                 # preview without sending
  schedule.py --layout                 # use LLM layout
        """,
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="poll continuously; only send update when schedule changes",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=60,
        metavar="SECS",
        help="poll interval when --loop is used (default: 60)",
    )
    parser.add_argument(
        "--lookahead",
        type=float,
        default=8.0,
        metavar="HOURS",
        help="how many hours ahead to include (default: 8)",
    )
    parser.add_argument(
        "--calendars",
        metavar="NAMES",
        help="comma-separated list of calendar names to include (default: all)",
    )
    parser.add_argument(
        "--stdout",
        action="store_true",
        help="print formatted text to stdout instead of sending to display",
    )
    parser.add_argument(
        "--layout",
        dest="use_layout",
        action="store_true",
        default=False,
        help="pipe through LLM layout before sending to board",
    )
    args = parser.parse_args()

    calendar_filter: set[str] | None = None
    if args.calendars:
        calendar_filter = {c.strip() for c in args.calendars.split(",")}

    prev_key: tuple | None = None

    while True:
        now_ts = int(time.time())
        try:
            events = fetch_events(args.lookahead, calendar_filter)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            if not args.loop:
                sys.exit(1)
            time.sleep(args.interval)
            continue

        key = _schedule_key(events, now_ts)

        if key != prev_key:
            text = format_schedule(events)

            if args.stdout:
                print(text)
            else:
                in_meeting = any(e["start"] <= now_ts < e["end"] for e in events)
                status = "IN MEETING" if in_meeting else f"{sum(1 for e in events if e['start'] > now_ts)} upcoming"
                print(f"Displaying: {status}", file=sys.stderr)
                rc = send_to_display(text, use_layout=args.use_layout)
                if rc != 0 and not args.loop:
                    sys.exit(rc)

            prev_key = key

        if not args.loop:
            break

        time.sleep(args.interval)


if __name__ == "__main__":
    main()
