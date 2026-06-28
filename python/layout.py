#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "anthropic",
# ]
# ///
"""
layout — LLM-powered message layout for a FlappyBoard display.

Reads a message from stdin or argument, queries the board's /v1/config for
dimensions, calls an Anthropic model to lay it out across rows and cols with
optional color markup, and writes the result to stdout — one line per row.

Pipe the output directly into flappyboard message:

  echo "Flight AA123 to LAX delayed 45 min" | python layout.py | flappyboard message
  python layout.py "Standup at 3pm in conf room B" | flappyboard message

Offline (skip board connection):
  python layout.py --rows 4 --cols 20 "Some message"

Config (~/.config/flappyboard/config.json — shared with flappyboard.py):

Single-board format (legacy):
  {
    "url": "https://192.168.1.100:8443",
    "token": "YOUR_BEARER_TOKEN",
    "fingerprint": "aabbcc..."   // optional SHA-256 TLS fingerprint
  }

Multi-board format:
  {
    "boards": [
      { "url": "https://192.168.1.100:8443", "token": "TOKEN_A" },
      { "url": "https://192.168.1.101:8443", "token": "TOKEN_B" }
    ]
  }

When multiple boards are configured, layout fetches dimensions from the first board.

Environment:
  ANTHROPIC_API_KEY    Your Anthropic API key (required unless the proxy doesn't need one).
  ANTHROPIC_BASE_URL   Optional base URL override, e.g. http://litellm-proxy:4000
                       (equivalent to --base-url; flag takes precedence if both set).
"""

import argparse
import json
import os
import re
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from flappyboard import make_request, load_config as _load_config, BoardError, DEFAULT_CONFIG_PATH, DEFAULT_MODEL


# ---------------------------------------------------------------------------
# Board config fetch
# ---------------------------------------------------------------------------

def fetch_board_config(board: dict) -> tuple[int, int, list[str]]:
    """Return (rows, cols, charset) from the board's /v1/config endpoint."""
    try:
        status, resp = make_request(
            board["url"], "GET", "/v1/config",
            board["token"],
            fingerprint=board.get("fingerprint"),
        )
    except BoardError as e:
        sys.exit(str(e))
    if status != 200:
        msg = resp.get("error", json.dumps(resp)) if isinstance(resp, dict) else resp
        sys.exit(f"Failed to fetch board config (HTTP {status}): {msg}")
    return resp.get("rows", 4), resp.get("cols", 20), resp.get("charset", [])


# ---------------------------------------------------------------------------
# LLM layout
# ---------------------------------------------------------------------------

_SYSTEM = """\
You are a layout engine for a split-flap (Solari) departure board — the kind \
seen in airports and train stations. Your task is to take an input message and \
reformat it to look great on the physical display.

HARD RULES:
1. Output EXACTLY {rows} lines. No more, no fewer.
2. Each line must contain AT MOST {cols} visible characters. \
Color markup tags do NOT count toward the visible character limit.
3. Use ONLY characters from the board's character set: {charset_display}
   Casing is exact — if the set contains "A" but not "a", you must write "A". \
If the set contains no lowercase letters, every letter in your output must be uppercase. \
Any character not in the set will be replaced with a space on the display. \
Substitute or abbreviate freely to stay within the set.
4. Output ONLY the bare lines — no code fences, no numbering, no commentary.

LAYOUT GUIDANCE:
- A plain word-wrapped baseline is provided. It already fits — use it as your starting point.
- Improve it: abbreviate verbose words, reorder for emphasis, tighten spacing.
- If content fits comfortably, you may rearrange it across rows for better visual balance.
- Fill unused rows with {cols} spaces (do not leave them empty).
- Center or left-align text as suits the content — departure boards typically \
left-align flight info but center short announcements.

COLOR — use it. A plain white board is boring. Color key words and phrases to \
add visual hierarchy and character. Every message should have at least one \
colorized element unless the content is genuinely neutral.

Palette and intent:
  <color='#FF6600'>text</color>   amber  — times, gate numbers, delays, caution
  <color='red'>text</color>       red    — cancellations, urgent alerts, warnings
  <color='#00CC44'>text</color>   green  — on-time, confirmed, positive status
  <color='#FFDD00'>text</color>   yellow — names, titles, quoted speakers, highlights
  <color='white'>text</color>     white  — emphasis on a single important word

Examples of good color use:
  - A quote: color the speaker's name yellow
  - A flight update: color the flight number amber, status red/green as appropriate
  - An announcement: color the key noun or action word white
  - A time or gate: color it amber
  - A social media handle: color it yellow

Do NOT color padding spaces, or punctuation between colored spans."""

_USER = """\
Board dimensions: {rows} rows × {cols} columns.
Allowed characters: {charset_display}

Original message:
{message}

Pre-wrapped baseline (already fits — improve it):
{baseline}"""


_TAG_RE = re.compile(r"(<[^>]+>)")


def _visible_len(line: str) -> int:
    """Return the number of visible (non-markup) characters in a line."""
    return len(_TAG_RE.sub("", line))


def _truncate_to_cols(line: str, cols: int) -> str:
    """Hard-truncate a line to cols visible characters, closing any open color tags."""
    parts = _TAG_RE.split(line)
    result: list[str] = []
    visible = 0
    open_color = 0

    for part in parts:
        if _TAG_RE.fullmatch(part):
            if part.startswith("</"):
                if open_color > 0:
                    result.append(part)
                    open_color -= 1
            else:
                result.append(part)
                open_color += 1
        else:
            remaining = cols - visible
            if remaining <= 0:
                break
            if len(part) <= remaining:
                result.append(part)
                visible += len(part)
            else:
                result.append(part[:remaining])
                visible = cols
                break

    result.extend(["</color>"] * open_color)
    return "".join(result)


def _center_horizontally(lines: list[str], cols: int) -> list[str]:
    """Center each non-empty line horizontally within cols.

    Strips surrounding spaces from the line, measures visible content width
    (excluding markup tags), then pads with spaces: half on the left, half on
    the right. If the padding is odd the extra space goes to the right.
    Empty lines are left untouched.
    """
    result = []
    for line in lines:
        content_len = len(_TAG_RE.sub("", line).strip())
        if content_len == 0 or content_len >= cols:
            result.append(line)
            continue
        padding = cols - content_len
        left = padding // 2
        right = padding - left
        result.append(" " * left + line.strip() + " " * right)
    return result


def _center_vertically(lines: list[str], rows: int) -> list[str]:
    """Center content lines vertically within rows.

    Strips leading and trailing blank lines, then redistributes the empty
    rows: half above, half below. If the blank count is odd the extra goes
    to the bottom.
    """
    content = lines[:]
    while content and not content[0].strip():
        content.pop(0)
    while content and not content[-1].strip():
        content.pop()

    empty = rows - len(content)
    if empty <= 0:
        return lines

    top = empty // 2
    bottom = empty - top
    return [""] * top + content + [""] * bottom


def _word_wrap(message: str, rows: int, cols: int) -> list[str]:
    """Word-wrap a plain-text message to fit rows×cols. Always succeeds."""
    plain = " ".join(message.split())  # normalise whitespace
    wrapped = textwrap.wrap(plain, width=cols, break_long_words=True, break_on_hyphens=True)
    while len(wrapped) < rows:
        wrapped.append("")
    return wrapped[:rows]


def _normalize_to_charset(lines: list[str], charset: list[str]) -> list[str]:
    """Map each visible character to its charset equivalent where possible.

    Color markup tags (<color='...'> and </color>) are left untouched.

    If charset is provided, characters absent from it are mapped to their
    uppercase variant if that exists in the set, otherwise left as-is.

    If charset is empty or contains no lowercase letters, all text is
    unconditionally uppercased — split-flap boards are uppercase-only by
    default and the LLM regularly ignores that instruction.
    """
    charset_set = set(charset)
    force_upper = not charset_set or not any(c.islower() for c in charset_set)

    def fix_char(c: str) -> str:
        if force_upper:
            return c.upper()
        if c in charset_set:
            return c
        upper = c.upper()
        if upper in charset_set:
            return upper
        return c  # board will substitute a space; leave for visibility

    def fix_text(text: str) -> str:
        return "".join(fix_char(c) for c in text)

    result = []
    for line in lines:
        # Split on tags so we only transform text nodes, not markup.
        parts = _TAG_RE.split(line)
        result.append("".join(p if _TAG_RE.fullmatch(p) else fix_text(p) for p in parts))
    return result


def layout_with_llm(
    message: str,
    rows: int,
    cols: int,
    charset: list[str],
    model: str,
    api_key: str,
    base_url: str | None = None,
) -> list[str]:
    import anthropic

    # Present charset as a readable quoted list, space shown explicitly.
    charset_display = " ".join(
        f'"{c}"' if c != " " else '"[space]"' for c in charset
    ) if charset else "all printable characters"

    # Step 1: word-wrap in code — guaranteed to fit, used as baseline and fallback.
    baseline = _word_wrap(message, rows, cols)

    # Step 2: ask the LLM to improve the baseline (add color, abbreviate, rebalance).
    client_kwargs: dict = {"api_key": api_key}
    if base_url:
        client_kwargs["base_url"] = base_url
    client = anthropic.Anthropic(**client_kwargs)

    system = _SYSTEM.format(rows=rows, cols=cols, charset_display=charset_display)
    user_content = _USER.format(
        rows=rows, cols=cols, charset_display=charset_display,
        message=message, baseline="\n".join(baseline),
    )
    response = client.messages.create(
        model=model, max_tokens=1024, system=system,
        messages=[{"role": "user", "content": user_content}],
    )

    llm_lines = response.content[0].text.splitlines()
    while len(llm_lines) < rows:
        llm_lines.append(" " * cols)
    llm_lines = llm_lines[:rows]

    # Step 3: if the LLM violated the column limit, fall back to the baseline.
    if any(_visible_len(l) > cols for l in llm_lines):
        lines = baseline
    else:
        lines = llm_lines

    # Hard-truncate any remaining overflows (e.g. a single word longer than cols).
    lines = [_truncate_to_cols(l, cols) if _visible_len(l) > cols else l for l in lines]

    lines = _center_vertically(lines, rows)
    lines = _center_horizontally(lines, cols)

    return _normalize_to_charset(lines, charset)


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="layout",
        description=(
            "LLM-powered message layout for a FlappyBoard display.\n\n"
            "Queries the board for its dimensions, uses an Anthropic model to\n"
            "reformat the message across rows/cols, and writes one line per row\n"
            "to stdout for piping into 'flappyboard message'."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  echo "Flight AA123 to LAX delayed 45 min" | python layout.py | flappyboard message
  python layout.py "Standup at 3pm in conf room B" | flappyboard message
  python layout.py --model claude-sonnet-4-6 "Complex event info"
  python layout.py --rows 4 --cols 20 "Offline test"
        """,
    )
    parser.add_argument(
        "text",
        nargs="?",
        metavar="TEXT",
        help="message text (omit to read from stdin)",
    )
    parser.add_argument(
        "--config",
        metavar="FILE",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"path to flappyboard config file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--model",
        metavar="MODEL",
        default=DEFAULT_MODEL,
        help=f"Anthropic model to use (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--rows",
        type=int,
        metavar="N",
        help="override board row count (skips /v1/config fetch if --cols also given)",
    )
    parser.add_argument(
        "--cols",
        type=int,
        metavar="N",
        help="override board column count (skips /v1/config fetch if --rows also given)",
    )
    parser.add_argument(
        "--base-url",
        metavar="URL",
        help=(
            "base URL for the Anthropic-compatible API endpoint "
            "(e.g. http://litellm-proxy:4000). "
            "Overrides the ANTHROPIC_BASE_URL env var."
        ),
    )
    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = build_parser()
    args = parser.parse_args()

    # Read message from arg or stdin.
    if args.text is not None:
        message = args.text.replace("\\n", "\n")
    elif not sys.stdin.isatty():
        message = sys.stdin.read().strip()
    else:
        parser.print_help()
        sys.exit(1)

    if not message:
        sys.exit("Message is empty.")

    # API key and optional base URL.
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    base_url = args.base_url or os.environ.get("ANTHROPIC_BASE_URL")
    if not api_key and not base_url:
        sys.exit(
            "ANTHROPIC_API_KEY environment variable is not set.\n"
            "Export it before running:  export ANTHROPIC_API_KEY=sk-ant-...\n"
            "If using a proxy that doesn't require a key, set --base-url and use a\n"
            "placeholder value:  export ANTHROPIC_API_KEY=unused"
        )

    # Board dimensions + charset: fetch from board unless both --rows and --cols given.
    charset: list[str] = []
    if args.rows is not None and args.cols is not None:
        rows, cols = args.rows, args.cols
    else:
        boards = _load_config(Path(args.config))
        rows, cols, charset = fetch_board_config(boards[0])
        if args.rows is not None:
            rows = args.rows
        if args.cols is not None:
            cols = args.cols

    lines = layout_with_llm(message, rows, cols, charset, args.model, api_key, base_url)
    print("\n".join(lines))


if __name__ == "__main__":
    main()
