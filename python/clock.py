#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""
clock — Display a live clock on a FlappyBoard.

Configures the board to 1 row with 4 columns and shows the current time
in Impact font in 12-hour format, updating each minute.

Columns:
  1. HH   width=2  charset: digits 0-9
  2. :    width=1  charset: ":"
  3. MM   width=2  charset: digits 0-9
  4. A/P  width=1  charset: A P

The board config is applied on startup and restored on exit unless
--no-restore is given.

Usage:
  clock.py
  clock.py --no-restore
  clock.py --loop-interval 5
"""

import argparse
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from flappyboard import make_request, load_config, BoardError

AM_CHAR = "a"
PM_CHAR = "p"

FONT = "Futura"

DIGITS = list("0123456789")

COLUMNS = [
    {"type": "text", "width": 2, "charset_override": DIGITS},                 # HH
    {"type": "text", "width": 1, "charset_override": [":"]},                  # :
    {"type": "text", "width": 2, "charset_override": DIGITS},                 # MM
    {"type": "text", "width": 1, "charset_override": [AM_CHAR, PM_CHAR],
     "font_override": {"color": "#FF9900"}},                                   # a/p
]


# ---------------------------------------------------------------------------
# Board helpers
# ---------------------------------------------------------------------------

def get_config(board: dict) -> dict:
    status, resp = make_request(
        board["url"], "GET", "/v1/config",
        board["token"], fingerprint=board.get("fingerprint"),
    )
    if status != 200:
        raise BoardError(f"GET /v1/config failed ({status}): {resp}")
    return resp


def put_config(board: dict, payload: dict) -> None:
    status, resp = make_request(
        board["url"], "PUT", "/v1/config",
        board["token"], body=payload,
        fingerprint=board.get("fingerprint"),
    )
    if status not in (200, 202):
        raise BoardError(f"PUT /v1/config failed ({status}): {resp}")


def post_message(board: dict, cells: list[str], font: str) -> None:
    """Send a single-row message with one cell per column."""
    row = [{"text": c} for c in cells]
    payload = {
        "message": {"rows": {"items": [row]}},
        "font": font,
    }
    status, resp = make_request(
        board["url"], "POST", "/v1/message",
        board["token"], body=payload,
        fingerprint=board.get("fingerprint"),
    )
    if status not in (200, 202):
        raise BoardError(f"POST /v1/message failed ({status}): {resp}")


# ---------------------------------------------------------------------------
# Time formatting
# ---------------------------------------------------------------------------

def format_cells(now: datetime) -> list[str]:
    """4 cells for the 4 columns: HH, :, MM, ㏂/㏘"""
    hh = now.strftime("%I")   # 12-hour, zero-padded
    mm = now.strftime("%M")
    ampm = AM_CHAR if now.hour < 12 else PM_CHAR
    return [hh, ":", mm, ampm]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Display a live clock on a FlappyBoard.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  clock.py
  clock.py --no-restore
  clock.py --loop-interval 5
        """,
    )
    parser.add_argument(
        "--no-restore",
        dest="restore",
        action="store_false",
        default=True,
        help="Do not restore original board config on exit",
    )
    parser.add_argument(
        "--loop-interval",
        type=int,
        default=10,
        metavar="SECS",
        help="How often (in seconds) to poll the time and refresh the display (default: 10)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path.home() / ".config" / "flappyboard" / "config.json",
        metavar="FILE",
        help="Path to flappyboard config file",
    )
    args = parser.parse_args()

    boards = load_config(args.config)

    # Use the first board only — a clock on one board is the common case.
    board = boards[0]

    # Save original config so we can restore it on exit.
    original_cfg: dict | None = None
    if args.restore:
        try:
            original_cfg = get_config(board)
            print("Saved original board config.", file=sys.stderr)
        except BoardError as e:
            print(f"warning: could not save config for restore: {e}", file=sys.stderr)

    # Apply clock board config: 1 row, 4 columns with per-column charsets.
    try:
        put_config(board, {"board": {"body": {
            "rows": 1,
            "font_default": {"name": FONT},
            "columns": COLUMNS,
        }}})
        print("Board configured: 1 row, 4 columns (HH : MM A/P), font=Impact", file=sys.stderr)
    except BoardError as e:
        sys.exit(f"error: could not configure board: {e}")

    # Restore on SIGINT / SIGTERM.
    def _restore_and_exit(signum, frame):
        print("\nInterrupted.", file=sys.stderr)
        if args.restore and original_cfg:
            try:
                put_config(board, original_cfg)
                print("Original board config restored.", file=sys.stderr)
            except BoardError as e:
                print(f"warning: could not restore config: {e}", file=sys.stderr)
        sys.exit(0)

    signal.signal(signal.SIGINT, _restore_and_exit)
    signal.signal(signal.SIGTERM, _restore_and_exit)

    last_cells: list[str] = []

    print("Clock running — press Ctrl-C to stop.", file=sys.stderr)

    while True:
        now = datetime.now()
        cells = format_cells(now)

        if cells != last_cells:
            try:
                post_message(board, cells, FONT)
                print(f"  {now.strftime('%H:%M:%S')}  →  {''.join(cells)}", file=sys.stderr)
                last_cells = cells
            except BoardError as e:
                print(f"error sending message: {e}", file=sys.stderr)

        time.sleep(args.loop_interval)


if __name__ == "__main__":
    main()
