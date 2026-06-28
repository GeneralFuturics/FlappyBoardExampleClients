#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "anthropic",
# ]
# ///
"""
slack — Summarize a Slack channel's recent messages and display on a FlappyBoard.

Fetches messages from a Slack channel over a configurable lookback window,
uses an Anthropic model to distill the discussion into a board-sized summary,
then sends it to the display via layout.py + flappyboard.py.

In --loop mode, re-polls on the given interval and posts a new summary whenever
the channel sees activity since the last poll.

Usage:
  slack.py --channel general
  slack.py --channel engineering --hours 4
  slack.py --channel ops --loop --interval 300
  slack.py --channel general --no-layout    # skip LLM layout pass
  slack.py --channel general --stdout       # print to stdout instead of sending

Environment:
  SLACK_BOT_TOKEN     Slack Bot User OAuth Token (xoxb-...).
                      Required scopes: channels:read, groups:read,
                      channels:history, groups:history, users:read.
  ANTHROPIC_API_KEY   Your Anthropic API key (required unless using --base-url
                      with a proxy that doesn't need one).
  ANTHROPIC_BASE_URL  Optional base URL override, e.g. http://litellm-proxy:4000
"""

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from flappyboard import DEFAULT_MODEL

SLACK_API_HOST = "slack.com"
HERE = Path(__file__).parent


# ---------------------------------------------------------------------------
# Slack Web API
# ---------------------------------------------------------------------------

def slack_get(path: str, token: str, params: dict | None = None) -> dict:
    qs = ("?" + urllib.parse.urlencode(params)) if params else ""
    conn = http.client.HTTPSConnection(SLACK_API_HOST)
    try:
        conn.request(
            "GET",
            f"/api/{path}{qs}",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        resp = conn.getresponse()
        body = json.loads(resp.read())
    finally:
        conn.close()

    if resp.status == 429:
        raise RuntimeError("Slack API rate limit exceeded — try again later.")
    if resp.status not in (200,):
        raise RuntimeError(f"Slack API HTTP {resp.status} for {path}")
    if not body.get("ok"):
        error = body.get("error", "unknown")
        if error == "invalid_auth":
            raise RuntimeError("Slack authentication failed — check SLACK_BOT_TOKEN.")
        if error == "missing_scope":
            needed = body.get("needed", "")
            raise RuntimeError(
                f"Slack token is missing scope: {needed}\n"
                "Add the required scopes in your Slack app settings."
            )
        if error == "channel_not_found":
            raise RuntimeError(
                "Channel not found — check the name and ensure the bot is a member."
            )
        if error == "not_in_channel":
            raise RuntimeError(
                "The bot is not a member of that channel.\n"
                "Invite it with /invite @<bot-name> in Slack."
            )
        raise RuntimeError(f"Slack API error: {error}")
    return body


def resolve_channel_id(name: str, token: str) -> str:
    """Return the channel ID for a channel name (with or without leading #)."""
    name = name.lstrip("#")
    cursor = None
    while True:
        params: dict = {"types": "public_channel,private_channel", "limit": "200", "exclude_archived": "true"}
        if cursor:
            params["cursor"] = cursor
        data = slack_get("conversations.list", token, params)
        for ch in data.get("channels", []):
            if ch.get("name") == name:
                return ch["id"]
        cursor = data.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    raise RuntimeError(
        f"Channel #{name} not found.\n"
        "Make sure the bot is a member and the channel name is spelled correctly."
    )


def fetch_messages(channel_id: str, token: str, oldest_ts: float) -> list[dict]:
    """Fetch all non-bot, non-join messages in a channel since oldest_ts."""
    messages: list[dict] = []
    cursor = None
    while True:
        params: dict = {
            "channel": channel_id,
            "oldest": str(oldest_ts),
            "limit": "200",
        }
        if cursor:
            params["cursor"] = cursor
        data = slack_get("conversations.history", token, params)
        for msg in data.get("messages", []):
            # Skip bot messages, join/leave notifications, and thread parents
            # with no text.
            if msg.get("subtype") in ("channel_join", "channel_leave", "bot_message"):
                continue
            if not msg.get("text", "").strip():
                continue
            messages.append(msg)
        cursor = data.get("response_metadata", {}).get("next_cursor")
        if not cursor or not data.get("has_more"):
            break
    # Return in chronological order.
    messages.sort(key=lambda m: float(m.get("ts", 0)))
    return messages


def resolve_users(user_ids: set[str], token: str) -> dict[str, str]:
    """Return a {user_id: display_name} mapping for the given IDs."""
    names: dict[str, str] = {}
    for uid in user_ids:
        try:
            data = slack_get("users.info", token, {"user": uid})
            profile = data.get("user", {}).get("profile", {})
            name = (
                profile.get("display_name")
                or profile.get("real_name")
                or uid
            )
            names[uid] = name.strip()
        except RuntimeError:
            names[uid] = uid
    return names


# ---------------------------------------------------------------------------
# LLM summarization
# ---------------------------------------------------------------------------

_SUMMARY_SYSTEM = """\
You summarize Slack channel activity for a split-flap departure board display.
Your output must be a single short paragraph — two or three sentences maximum —
that captures the main topics, decisions, or action items from the conversation.
Write in the present or past tense, plain English, no bullet points, no markdown.
Keep it factual and informative. If there is nothing meaningful, say so briefly."""

_SUMMARY_USER = """\
Slack channel: #{channel}
Time window: last {hours} hour(s)
Number of messages: {count}

Messages (format: "Author: text"):
{transcript}

Summarize the key discussion points, decisions, or action items in 1-3 plain sentences."""


def summarize_messages(
    channel: str,
    messages: list[dict],
    user_names: dict[str, str],
    hours: float,
    model: str,
    api_key: str,
    base_url: str | None = None,
) -> str:
    """Call the LLM to summarize message list; return a plain-text string."""
    import anthropic

    lines: list[str] = []
    for msg in messages[:150]:  # cap at 150 messages to stay within token limits
        uid = msg.get("user", "")
        author = user_names.get(uid, uid) or "unknown"
        text = msg.get("text", "").replace("\n", " ").strip()
        lines.append(f"{author}: {text}")

    transcript = "\n".join(lines) if lines else "(no messages)"

    client_kwargs: dict = {"api_key": api_key}
    if base_url:
        client_kwargs["base_url"] = base_url
    client = anthropic.Anthropic(**client_kwargs)

    response = client.messages.create(
        model=model,
        max_tokens=256,
        system=_SUMMARY_SYSTEM,
        messages=[
            {
                "role": "user",
                "content": _SUMMARY_USER.format(
                    channel=channel,
                    hours=hours,
                    count=len(messages),
                    transcript=transcript,
                ),
            }
        ],
    )
    return response.content[0].text.strip()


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
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Summarize a Slack channel and display on FlappyBoard.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  slack.py --channel general
  slack.py --channel engineering --hours 4
  slack.py --channel ops --loop --interval 300
  slack.py --channel general --no-layout
  slack.py --channel general --stdout
        """,
    )
    parser.add_argument(
        "--channel", required=True, metavar="NAME",
        help="Slack channel name (with or without leading #)",
    )
    parser.add_argument(
        "--hours", type=float, default=1.0, metavar="N",
        help="How many hours of history to summarize (default: 1)",
    )
    parser.add_argument(
        "--loop", action="store_true",
        help="Poll continuously and post a new summary when there is new activity",
    )
    parser.add_argument(
        "--interval", type=int, default=300, metavar="SECS",
        help="Poll interval when --loop is used in seconds (default: 300)",
    )
    parser.add_argument(
        "--model", metavar="MODEL", default=DEFAULT_MODEL,
        help=f"Anthropic model for summarization (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--base-url", metavar="URL",
        help=(
            "Base URL for an Anthropic-compatible API endpoint "
            "(e.g. http://litellm-proxy:4000). "
            "Overrides the ANTHROPIC_BASE_URL env var."
        ),
    )
    parser.add_argument(
        "--no-layout", dest="use_layout", action="store_false", default=True,
        help="Skip LLM layout pass — send summary text directly via flappyboard message",
    )
    parser.add_argument(
        "--stdout", action="store_true",
        help="Print summary to stdout instead of sending to the display",
    )
    args = parser.parse_args()

    slack_token = os.environ.get("SLACK_BOT_TOKEN")
    if not slack_token:
        sys.exit(
            "SLACK_BOT_TOKEN environment variable is not set.\n"
            "Create a Slack app at https://api.slack.com/apps, add a Bot Token,\n"
            "grant scopes: channels:read groups:read channels:history groups:history users:read,\n"
            "install it to your workspace, and export the xoxb-... token."
        )

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    base_url = args.base_url or os.environ.get("ANTHROPIC_BASE_URL")
    if not api_key and not base_url:
        sys.exit(
            "ANTHROPIC_API_KEY environment variable is not set.\n"
            "Export it before running:  export ANTHROPIC_API_KEY=sk-ant-...\n"
            "If using a proxy that doesn't need a key, set --base-url and\n"
            "use a placeholder:  export ANTHROPIC_API_KEY=unused"
        )

    # Resolve channel ID once.
    channel_name = args.channel.lstrip("#")
    print(f"Resolving channel #{channel_name}...", file=sys.stderr)
    try:
        channel_id = resolve_channel_id(channel_name, slack_token)
    except RuntimeError as e:
        sys.exit(f"error: {e}")
    print(f"  channel ID: {channel_id}", file=sys.stderr)

    # In loop mode track the last message timestamp so we only re-summarize
    # when there are genuinely new messages.
    last_newest_ts: float = 0.0
    first_run = True

    while True:
        window_seconds = args.hours * 3600
        oldest_ts = time.time() - window_seconds

        try:
            messages = fetch_messages(channel_id, slack_token, oldest_ts)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            if not args.loop:
                sys.exit(1)
            time.sleep(args.interval)
            continue

        if not messages:
            if first_run:
                print(
                    f"No messages in #{channel_name} in the last {args.hours}h.",
                    file=sys.stderr,
                )
                if not args.loop:
                    sys.exit(0)
            first_run = False
            time.sleep(args.interval)
            continue

        newest_ts = float(messages[-1].get("ts", 0))

        # In loop mode skip if nothing new has arrived.
        if args.loop and not first_run and newest_ts <= last_newest_ts:
            time.sleep(args.interval)
            continue

        last_newest_ts = newest_ts

        # Resolve user IDs to display names for a readable transcript.
        user_ids = {m.get("user", "") for m in messages if m.get("user")}
        try:
            user_names = resolve_users(user_ids, slack_token)
        except RuntimeError as e:
            print(f"warning: could not resolve user names: {e}", file=sys.stderr)
            user_names = {}

        print(
            f"Summarizing {len(messages)} message(s) from #{channel_name} "
            f"(last {args.hours}h)...",
            file=sys.stderr,
        )

        try:
            summary = summarize_messages(
                channel_name, messages, user_names,
                args.hours, args.model, api_key, base_url,
            )
        except Exception as e:
            print(f"error: LLM summarization failed: {e}", file=sys.stderr)
            if not args.loop:
                sys.exit(1)
            time.sleep(args.interval)
            continue

        # Prefix with channel name so it's clear on the board what we're showing.
        display_text = f"#{channel_name}: {summary}"

        if args.stdout:
            print(display_text)
        else:
            print(f"Summary: {summary[:80]}{'...' if len(summary) > 80 else ''}", file=sys.stderr)
            rc = send_to_display(display_text, use_layout=args.use_layout)
            if rc != 0 and not args.loop:
                sys.exit(rc)

        first_run = False

        if not args.loop:
            break

        time.sleep(args.interval)


if __name__ == "__main__":
    main()
