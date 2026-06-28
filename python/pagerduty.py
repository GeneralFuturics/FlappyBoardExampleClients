#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""
pagerduty — Fetch active PagerDuty incidents and display on a FlappyBoard.

Polls the PagerDuty REST API v2 for triggered/acknowledged incidents and sends
each new one to the display via layout.py + flappyboard.py.  In --loop mode,
re-polls continuously and shows each newly triggered incident as it arrives.

If there are no active incidents, optionally displays an all-clear message.

Usage:
  pagerduty.py
  pagerduty.py --loop --interval 60
  pagerduty.py --all-clear            # show "ALL CLEAR" when no incidents
  pagerduty.py --no-layout            # skip LLM formatting
  pagerduty.py --stdout               # print to stdout instead of sending

Environment:
  PAGERDUTY_TOKEN    PagerDuty REST API v2 token (required).
                     Create one under My Profile → User Settings → API Access in PD.
"""

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

PD_API_HOST = "api.pagerduty.com"
HERE = Path(__file__).parent

URGENCY_ORDER = {"high": 0, "low": 1}
STATUS_ORDER = {"triggered": 0, "acknowledged": 1}


# ---------------------------------------------------------------------------
# PagerDuty API
# ---------------------------------------------------------------------------

def pd_get(path: str, token: str) -> dict:
    conn = http.client.HTTPSConnection(PD_API_HOST)
    headers = {
        "Accept": "application/vnd.pagerduty+json;version=2",
        "Authorization": f"Token token={token}",
        "Content-Type": "application/json",
    }
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
    finally:
        conn.close()
    if resp.status == 401:
        raise RuntimeError("PagerDuty authentication failed — check PAGERDUTY_TOKEN.")
    if resp.status == 403:
        raise RuntimeError("PagerDuty API forbidden — token may lack read permissions.")
    if resp.status == 429:
        raise RuntimeError("PagerDuty API rate limit exceeded.")
    if resp.status not in (200,):
        raise RuntimeError(f"PagerDuty API error {resp.status} for {path}")
    return json.loads(body)


def fetch_active_incidents(token: str, service_ids: list[str] | None = None) -> list[dict]:
    """Return all triggered/acknowledged incidents, most urgent first."""
    params: dict = {
        "statuses[]": ["triggered", "acknowledged"],
        "sort_by": "urgency:desc",
        "limit": "100",
    }
    if service_ids:
        params["service_ids[]"] = service_ids

    # urllib.parse.urlencode handles list values with doseq=True.
    qs = urllib.parse.urlencode(params, doseq=True)
    data = pd_get(f"/incidents?{qs}", token)
    return data.get("incidents", [])


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def format_incident(incident: dict, total: int) -> str:
    """Return a natural-language string describing the incident for layout.py."""
    title = incident.get("title", "Unknown incident").strip()
    service = incident.get("service", {}).get("summary", "").strip()
    urgency = incident.get("urgency", "").upper()
    status = incident.get("status", "").upper()
    number = incident.get("incident_number", "")

    parts = []
    if urgency:
        parts.append(f"[{urgency}]")
    parts.append(title)

    first_line = " ".join(parts)

    second_parts = []
    if service:
        second_parts.append(service)
    if status:
        second_parts.append(status)
    if number:
        second_parts.append(f"#{number}")
    if total > 1:
        second_parts.append(f"+{total - 1} more")

    second_line = "  ".join(second_parts) if second_parts else ""
    return f"{first_line}\n{second_line}" if second_line else first_line


def format_all_clear() -> str:
    return "All PagerDuty incidents resolved — all systems operational."


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------

def send_to_display(text: str, use_layout: bool) -> int:
    """
    Send text to the FlappyBoard.  With use_layout=True, pipes through layout.py
    first.  Returns the exit code of the final command.
    """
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
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch active PagerDuty incidents and display on FlappyBoard.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  pagerduty.py
  pagerduty.py --loop --interval 60
  pagerduty.py --all-clear
  pagerduty.py --service-id PABC123 --service-id PDEF456
  pagerduty.py --no-layout
  pagerduty.py --stdout
        """,
    )
    parser.add_argument(
        "--loop", action="store_true",
        help="Poll continuously and display each new incident as it arrives",
    )
    parser.add_argument(
        "--interval", type=int, default=60, metavar="SECS",
        help="Poll interval when --loop is used (default: 60)",
    )
    parser.add_argument(
        "--service-id", metavar="ID", action="append", dest="service_ids",
        help="Limit to specific PagerDuty service IDs (repeatable)",
    )
    parser.add_argument(
        "--all-clear", action="store_true",
        help="Display an all-clear message when there are no active incidents",
    )
    parser.add_argument(
        "--no-layout", dest="use_layout", action="store_false", default=True,
        help="Skip LLM layout — send raw text via flappyboard message",
    )
    parser.add_argument(
        "--stdout", action="store_true",
        help="Print formatted text to stdout instead of sending to display",
    )
    args = parser.parse_args()

    token = os.environ.get("PAGERDUTY_TOKEN")
    if not token:
        sys.exit(
            "PAGERDUTY_TOKEN environment variable is not set.\n"
            "Export it before running:  export PAGERDUTY_TOKEN=<your-api-token>\n"
            "Create a token under My Profile → User Settings → API Access in PagerDuty."
        )

    # Track which incident IDs have already been displayed.
    seen: set[str] = set()
    last_was_all_clear = False
    first_run = True

    while True:
        try:
            incidents = fetch_active_incidents(token, service_ids=args.service_ids)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            if not args.loop:
                sys.exit(1)
            time.sleep(args.interval)
            continue

        if not incidents:
            if args.all_clear and (first_run or not last_was_all_clear):
                text = format_all_clear()
                if args.stdout:
                    print(text)
                else:
                    print("No active incidents — sending all-clear.", file=sys.stderr)
                    send_to_display(text, use_layout=args.use_layout)
                last_was_all_clear = True
            elif first_run and not args.all_clear:
                print("No active PagerDuty incidents.", file=sys.stderr)
                if not args.loop:
                    sys.exit(0)

            first_run = False
            if not args.loop:
                break
            time.sleep(args.interval)
            continue

        last_was_all_clear = False

        # Show the highest-urgency incident that hasn't been seen yet.
        # Incidents are already sorted urgency:desc by the API.
        new_incidents = [i for i in incidents if i["id"] not in seen]

        if not new_incidents:
            first_run = False
            if not args.loop:
                break
            time.sleep(args.interval)
            continue

        # In loop mode show only the single most urgent new incident per poll
        # to avoid flooding the display on the first run.
        to_show = new_incidents[:1]

        total = len(incidents)
        for incident in to_show:
            seen.add(incident["id"])
            text = format_incident(incident, total)

            if args.stdout:
                print(text)
            else:
                label = f"#{incident.get('incident_number', '?')} {incident.get('title', '')[:40]}"
                print(f"Displaying: {label}", file=sys.stderr)
                rc = send_to_display(text, use_layout=args.use_layout)
                if rc != 0 and not args.loop:
                    sys.exit(rc)

        first_run = False

        if not args.loop:
            break

        time.sleep(args.interval)


if __name__ == "__main__":
    main()
