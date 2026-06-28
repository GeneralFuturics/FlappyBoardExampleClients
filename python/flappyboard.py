#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""
flappyboard — CLI client for FlappyBoard displays.

Config file (~/.config/flappyboard/config.json by default).

Single-board format (legacy):
  {
    "url": "https://192.168.1.100:8443",
    "token": "YOUR_BEARER_TOKEN",
    "fingerprint": "aabbcc..."   // optional SHA-256 of TLS cert (no colons)
  }

Multi-board format:
  {
    "boards": [
      { "url": "https://192.168.1.100:8443", "token": "TOKEN_A" },
      { "url": "https://192.168.1.101:8443", "token": "TOKEN_B", "fingerprint": "aabbcc..." }
    ]
  }

Commands are executed against all configured boards in parallel.

Usage:
  flappyboard message "Hello World"
  flappyboard message --center "Hello World"
  flappyboard message --center-h "Hello World"
  flappyboard message --center-v "Line 1\\nLine 2"
  echo "Hello" | flappyboard message
  flappyboard clear
  flappyboard status
  flappyboard config get
  flappyboard config set --rows 6
  flappyboard config set --flip-speed 1.5
  flappyboard config set --columns columns.json
  flappyboard config set --columns-clear
  flappyboard config set --header-image logo.png --header-height 80
  flappyboard config set --footer-image ""          # clear footer
  flappyboard config save board.json
  flappyboard config restore board.json
  flappyboard config reset
  flappyboard theme list
  flappyboard theme apply "Airport White"

When multiple boards are configured, save/restore treat the filename as a prefix and
append _{hostname}_{port} to distinguish each board's file, e.g.:
  board_192.168.1.100_8443.json
  board_192.168.1.101_9000.json
"""

import argparse
import base64
import concurrent.futures
import hashlib
import struct
import http.client
import json
import ssl
import sys
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlparse

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "flappyboard" / "config.json"
DEFAULT_MODEL = "claude-haiku-4-5-20251001"
THEMES_PATH = Path(__file__).parent / "themes.json"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class BoardError(Exception):
    """Raised when a board command fails (instead of calling sys.exit)."""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config(path: Path) -> list[dict]:
    """Load config and always return a list of board dicts."""
    if not path.exists():
        sys.exit(
            f"Config file not found: {path}\n\n"
            "Create it with contents like:\n"
            "  {\n"
            '    "boards": [\n'
            '      { "url": "https://<ip>:8443", "token": "<bearer-key>" }\n'
            "    ]\n"
            "  }"
        )
    try:
        with open(path) as f:
            config = json.load(f)
    except json.JSONDecodeError as e:
        sys.exit(f"Invalid JSON in config file {path}: {e}")

    # Multi-board format
    if "boards" in config:
        boards = config["boards"]
        if not isinstance(boards, list) or not boards:
            sys.exit('Config "boards" must be a non-empty list.')
        for i, b in enumerate(boards):
            for key in ("url", "token"):
                if key not in b:
                    sys.exit(f'Board #{i + 1} is missing required field "{key}".')
        return boards

    # Legacy single-board format
    for key in ("url", "token"):
        if key not in config:
            sys.exit(f'Config file is missing required field "{key}".')
    return [config]


def _board_file_path(base: Path, url: str) -> Path:
    """Return per-board file path when multiple boards are configured."""
    parsed = urlparse(url)
    hostname = parsed.hostname or url
    port = parsed.port or 443
    return base.parent / f"{base.stem}_{hostname}_{port}{base.suffix}"


def load_themes() -> list[dict]:
    if not THEMES_PATH.exists():
        sys.exit(f"Themes file not found: {THEMES_PATH}")
    try:
        with open(THEMES_PATH) as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        sys.exit(f"Invalid JSON in themes file: {e}")


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def make_request(
    base_url: str,
    method: str,
    path: str,
    token: str,
    body: dict | None = None,
    fingerprint: str | None = None,
) -> tuple[int, dict | str]:
    parsed = urlparse(base_url)
    host = parsed.hostname
    port = parsed.port or 443

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    try:
        conn = http.client.HTTPSConnection(host, port, context=ctx, timeout=10)
        conn.connect()
    except OSError as e:
        raise BoardError(f"Could not connect to {host}:{port} — {e}")

    if fingerprint:
        cert_der = conn.sock.getpeercert(binary_form=True)
        actual = hashlib.sha256(cert_der).hexdigest().lower()
        expected = fingerprint.replace(":", "").lower()
        if actual != expected:
            conn.close()
            raise BoardError(
                "TLS certificate fingerprint mismatch!\n"
                f"  Expected: {expected}\n"
                f"  Got:      {actual}"
            )

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    body_bytes = json.dumps(body).encode() if body is not None else b""
    if body_bytes:
        headers["Content-Length"] = str(len(body_bytes))

    try:
        conn.request(method, path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
    except OSError as e:
        raise BoardError(f"Request failed: {e}")
    finally:
        conn.close()

    try:
        return status, json.loads(data)
    except (json.JSONDecodeError, ValueError):
        return status, data.decode(errors="replace")


# ---------------------------------------------------------------------------
# Commands  (each returns a string result or raises BoardError)
# ---------------------------------------------------------------------------

def cmd_message(board: dict, args: argparse.Namespace) -> str:
    if args.text is not None:
        text = args.text.replace("\\n", "\n")
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        sys.exit(
            "Provide message text as an argument or pipe it via stdin.\n"
            '  flappyboard message "Hello World"\n'
            "  echo Hello | flappyboard message"
        )

    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        sys.exit("Message is empty.")

    center_h = args.center_h or args.center
    center_v = args.center_v or args.center

    # Build cells: one cell per line. Alignment is declarative — no need to fetch
    # board cols/rows for centering; the board applies it during rendering.
    cell_alignment = "center" if center_h else None

    items = []
    for line in lines:
        cell: dict = {"text": line}
        if cell_alignment:
            cell["alignment"] = cell_alignment
        items.append([cell])

    rows_obj: dict = {"items": items}
    if center_v:
        rows_obj["vertical_alignment"] = "center"

    payload: dict = {"message": {"rows": rows_obj}}
    if args.flip_speed is not None:
        payload["flip_speed"] = args.flip_speed
    if args.font:
        payload["font"] = args.font

    status, resp = make_request(
        board["url"], "POST", "/v1/message",
        board["token"], body=payload,
        fingerprint=board.get("fingerprint"),
    )
    if status == 202:
        warnings = resp.get("warnings", []) if isinstance(resp, dict) else []
        if warnings:
            for w in warnings:
                print(f"  warning: {w}", file=sys.stderr)
        return "Message accepted."
    _raise_error(status, resp)


def cmd_status(board: dict, args: argparse.Namespace) -> str:
    status, resp = make_request(
        board["url"], "GET", "/v1/status",
        board["token"],
        fingerprint=board.get("fingerprint"),
    )
    if status == 200:
        return "Board is running."
    _raise_error(status, resp)


def cmd_config_get(board: dict, args: argparse.Namespace) -> str:
    status, resp = make_request(
        board["url"], "GET", "/v1/config",
        board["token"],
        fingerprint=board.get("fingerprint"),
    )
    if status == 200:
        return json.dumps(resp, indent=2)
    _raise_error(status, resp)


def cmd_config_save(board: dict, file_path: Path) -> str:
    status, resp = make_request(
        board["url"], "GET", "/v1/config",
        board["token"],
        fingerprint=board.get("fingerprint"),
    )
    if status == 200:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(json.dumps(resp, indent=2))
        return f"Config saved to {file_path}."
    _raise_error(status, resp)


def cmd_config_restore(board: dict, file_path: Path) -> str:
    if not file_path.exists():
        raise BoardError(f"Config file not found: {file_path}")
    try:
        payload = json.loads(file_path.read_text())
    except json.JSONDecodeError as e:
        raise BoardError(f"Invalid JSON in {file_path}: {e}")
    status, resp = make_request(
        board["url"], "PUT", "/v1/config",
        board["token"], body=payload,
        fingerprint=board.get("fingerprint"),
    )
    if status == 202:
        return f"Config restored from {file_path}."
    _raise_error(status, resp)


def _image_natural_height(data: bytes) -> int | None:
    """Return the pixel height of a PNG or JPEG, or None if unrecognised."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return struct.unpack(">I", data[20:24])[0]
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 3 < len(data):
            if data[i] != 0xFF:
                break
            marker = data[i + 1]
            seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 8 < len(data):
                    return struct.unpack(">H", data[i + 5 : i + 7])[0]
            i += 2 + seg_len
    return None


def _read_image(path_str: str) -> tuple[str, int | None]:
    """Read an image file. Returns (base64_string, natural_height_in_pixels)."""
    p = Path(path_str)
    if not p.exists():
        sys.exit(f"Image file not found: {p}")
    data = p.read_bytes()
    return base64.b64encode(data).decode(), _image_natural_height(data)


def cmd_config_set(board: dict, args: argparse.Namespace) -> str:
    # Build the nested payload structure
    body: dict = {}
    font_default: dict = {}
    board_payload: dict = {}
    header: dict = {}
    footer: dict = {}

    if args.rows is not None:
        body["rows"] = args.rows
    if args.flip_speed is not None:
        body["flip_speed"] = args.flip_speed
    if args.font is not None:
        font_default["name"] = args.font
    if args.font_color is not None:
        font_default["color"] = args.font_color
    if font_default:
        body["font_default"] = font_default
    if args.row_spacing_ratio is not None:
        body["row_spacing_ratio"] = args.row_spacing_ratio
    if args.character_theme is not None:
        body["character_theme_default"] = args.character_theme
    if args.flap_color is not None:
        body["flap_color"] = args.flap_color

    # Column layout
    if args.columns_clear:
        body["columns"] = []
    elif args.columns is not None:
        p = Path(args.columns)
        if not p.exists():
            sys.exit(f"Columns file not found: {p}")
        try:
            columns = json.loads(p.read_text())
        except json.JSONDecodeError as e:
            sys.exit(f"Invalid JSON in columns file: {e}")
        if not isinstance(columns, list):
            sys.exit("Columns file must contain a JSON array.")
        body["columns"] = columns

    if body:
        board_payload["body"] = body

    if args.board_color is not None:
        board_payload["background_color"] = args.board_color

    # Header image
    natural_h: int | None = None
    if args.header_image is not None:
        if args.header_image:
            b64, natural_h = _read_image(args.header_image)
            header["image"] = b64
        else:
            header["image"] = ""
    if args.header_height is not None:
        header["height"] = args.header_height
    elif natural_h is not None:
        header["height"] = natural_h
    if args.header_align is not None:
        header["alignment"] = args.header_align
    if header:
        board_payload["header"] = header

    # Footer image
    natural_h = None
    if args.footer_image is not None:
        if args.footer_image:
            b64, natural_h = _read_image(args.footer_image)
            footer["image"] = b64
        else:
            footer["image"] = ""
    if args.footer_height is not None:
        footer["height"] = args.footer_height
    elif natural_h is not None:
        footer["height"] = natural_h
    if args.footer_align is not None:
        footer["alignment"] = args.footer_align
    if footer:
        board_payload["footer"] = footer

    payload: dict = {}
    if board_payload:
        payload["board"] = board_payload
    if args.show_startup_hint is not None:
        payload["show_startup_hint"] = args.show_startup_hint

    if not payload:
        sys.exit("No settings specified. Use --rows, --flip-speed, --columns, etc.")

    status, resp = make_request(
        board["url"], "PUT", "/v1/config",
        board["token"], body=payload,
        fingerprint=board.get("fingerprint"),
    )
    if status == 202:
        return "Config updated."
    _raise_error(status, resp)


def cmd_config_reset(board: dict, args: argparse.Namespace) -> str:
    status, resp = make_request(
        board["url"], "DELETE", "/v1/config",
        board["token"],
        fingerprint=board.get("fingerprint"),
    )
    if status == 202:
        return "Config reset to device defaults."
    _raise_error(status, resp)


def cmd_images_list(board: dict, args: argparse.Namespace) -> str:
    status, resp = make_request(
        board["url"], "GET", "/v1/images",
        board["token"],
        fingerprint=board.get("fingerprint"),
    )
    if status == 200 and isinstance(resp, dict):
        labels = resp.get("labels", [])
        return f"{len(labels)} image(s): {', '.join(labels)}" if labels else "No images uploaded."
    _raise_error(status, resp)


def cmd_images_delete(board: dict, args: argparse.Namespace) -> str:
    label = args.label.upper()
    status, resp = make_request(
        board["url"], "DELETE", f"/v1/images/{label}",
        board["token"],
        fingerprint=board.get("fingerprint"),
    )
    if status == 200:
        return f"Deleted image: {label}"
    _raise_error(status, resp)


def cmd_images_clear(board: dict, args: argparse.Namespace) -> str:
    status, resp = make_request(
        board["url"], "GET", "/v1/images",
        board["token"],
        fingerprint=board.get("fingerprint"),
    )
    if status != 200 or not isinstance(resp, dict):
        _raise_error(status, resp)
    labels = resp.get("labels", [])
    if not labels:
        return "No images to delete."

    def _delete_one(label: str) -> None:
        make_request(
            board["url"], "DELETE", f"/v1/images/{label}",
            board["token"],
            fingerprint=board.get("fingerprint"),
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(labels)) as ex:
        list(ex.map(_delete_one, labels))
    return f"Deleted {len(labels)} image(s)."


def cmd_clear(board: dict, args: argparse.Namespace) -> str:
    status, resp = make_request(
        board["url"], "DELETE", "/v1/board",
        board["token"],
        fingerprint=board.get("fingerprint"),
    )
    if status == 202:
        return "Board cleared."
    _raise_error(status, resp)


def cmd_theme_list(args: argparse.Namespace, boards: list[dict]) -> None:
    themes = load_themes()
    print()
    for i, t in enumerate(themes, 1):
        print(f"  {i}. {t['name']}")
        print(f"     {t['description']}")
        print(f"     board={t['board_color']}  flap={t['flap_color']}  text={t['default_font_color']}")
        print()


def cmd_theme_apply(board: dict, payload: dict) -> str:
    """Apply a pre-built theme payload to a single board."""
    status, resp = make_request(
        board["url"], "PUT", "/v1/config",
        board["token"], body=payload,
        fingerprint=board.get("fingerprint"),
    )
    if status in (200, 202):
        return "Done."
    _raise_error(status, resp)


def _raise_error(status: int, resp) -> NoReturn:
    if isinstance(resp, dict):
        msg = resp.get("error", json.dumps(resp))
    else:
        msg = resp
    raise BoardError(f"Response {status}: {msg}")


def color_tag(color: str, text: str) -> str:
    """Wrap text in a board color markup tag: <color='NAME'>text</color>."""
    return f"<color='{color}'>{text}</color>"


# ---------------------------------------------------------------------------
# Parallel dispatch
# ---------------------------------------------------------------------------

def run_on_boards(boards: list[dict], fn, *fn_args) -> bool:
    """
    Call fn(board, *fn_args) for every board in parallel.
    Prints results (prefixed by URL when more than one board).
    Returns True if all succeeded, False if any failed.
    """
    multi = len(boards) > 1

    def run_one(board):
        return board, fn(board, *fn_args)

    results = {}
    errors = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(boards)) as ex:
        futures = {ex.submit(run_one, b): b for b in boards}
        for fut in concurrent.futures.as_completed(futures):
            board = futures[fut]
            try:
                _, output = fut.result()
                results[board["url"]] = output
            except BoardError as e:
                errors[board["url"]] = str(e)

    # Print in original board order so output is deterministic.
    all_ok = True
    for board in boards:
        url = board["url"]
        prefix = f"[{url}] " if multi else ""
        if url in results:
            output = results[url]
            if output:
                for line in output.splitlines():
                    print(f"{prefix}{line}")
        else:
            for line in errors[url].splitlines():
                print(f"{prefix}{line}", file=sys.stderr)
            all_ok = False

    return all_ok


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flappyboard",
        description="CLI client for FlappyBoard displays.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  flappyboard message "Hello World"
  flappyboard message --center "Hello World"
  flappyboard message --center-h "Hello World"
  flappyboard message --center-v "Departures\\nGate 12"
  echo "Hello" | flappyboard message
  flappyboard message --flip-speed 0.5 "Fast flip"
  flappyboard clear
  flappyboard status
  flappyboard config get
  flappyboard config set --rows 6 --flip-speed 1.5
  flappyboard config set --columns columns.json
  flappyboard config set --columns-clear
  flappyboard config set --header-image logo.png --header-height 80 --header-align center
  flappyboard config set --footer-image logo.png --footer-height 60
  flappyboard config set --footer-image ""           # clear footer
  flappyboard config save board.json                 # single board: writes board.json
  flappyboard config save board.json                 # multi-board: writes board_<host>_<port>.json each
  flappyboard config restore board.json              # restore from file (or per-board prefix)
  flappyboard config reset                           # reset config to device defaults
  flappyboard theme list
  flappyboard theme apply "Airport White"
        """,
    )
    parser.add_argument(
        "--config",
        metavar="FILE",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"path to config file (default: {DEFAULT_CONFIG_PATH})",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # ---- message ----
    p_msg = sub.add_parser(
        "message",
        help="send a message to the board",
        description=(
            "Send a message to the board. "
            "Text may contain \\n for line breaks, or omit TEXT to read from stdin."
        ),
    )
    p_msg.add_argument(
        "text",
        nargs="?",
        metavar="TEXT",
        help="message text (use \\n for line breaks; omit to read from stdin)",
    )
    p_msg.add_argument(
        "--flip-speed",
        type=float,
        dest="flip_speed",
        metavar="MULT",
        help="flip speed multiplier (1.0 = default, 0.5 = twice as fast)",
    )
    p_msg.add_argument(
        "--font",
        metavar="NAME",
        help="font name override (must be installed on the device)",
    )
    p_msg.add_argument(
        "--center-h",
        action="store_true",
        dest="center_h",
        default=False,
        help="center each line of text horizontally within the column",
    )
    p_msg.add_argument(
        "--center-v",
        action="store_true",
        dest="center_v",
        default=False,
        help="center the block of rows vertically on the board",
    )
    p_msg.add_argument(
        "--center",
        action="store_true",
        default=False,
        help="center the message both horizontally and vertically (shorthand for --center-h --center-v)",
    )

    # ---- clear ----
    sub.add_parser("clear", help="clear all cells on the board immediately")

    # ---- status ----
    sub.add_parser("status", help="check whether the board server is running")

    # ---- config ----
    p_cfg = sub.add_parser("config", help="get or set board configuration")
    cfg_sub = p_cfg.add_subparsers(dest="config_command", required=True)

    cfg_sub.add_parser("get", help="print current board configuration as JSON")

    cfg_sub.add_parser(
        "reset",
        help="reset all board configuration to device defaults",
        description=(
            "Resets all board configuration (rows, colors, fonts, columns, header/footer images, etc.) "
            "to the adaptive defaults for this device. This cannot be undone — "
            "use `config save` first if you want to preserve the current state."
        ),
    )

    p_save = cfg_sub.add_parser(
        "save",
        help="save current board config to a file",
        description=(
            "Fetch the current config from each board and write it to a JSON file. "
            "With multiple boards the filename is treated as a prefix: each board's "
            "config is saved to <stem>_<host>_<port><suffix> (e.g. board_192.168.1.1_8443.json)."
        ),
    )
    p_save.add_argument("file", metavar="FILE", help="output file path (.json)")

    p_restore = cfg_sub.add_parser(
        "restore",
        help="restore board config from a file",
        description=(
            "Read a previously saved config file and push it to each board via PUT /v1/config. "
            "With multiple boards the filename is treated as a prefix: each board reads from "
            "<stem>_<host>_<port><suffix> (e.g. board_192.168.1.1_8443.json)."
        ),
    )
    p_restore.add_argument("file", metavar="FILE", help="config file to restore (.json)")

    p_set = cfg_sub.add_parser("set", help="update board configuration")
    p_set.add_argument("--rows", type=int, metavar="N", help="number of rows")
    p_set.add_argument(
        "--flip-speed",
        type=float,
        dest="flip_speed",
        metavar="MULT",
        help="default flip speed multiplier",
    )
    p_set.add_argument(
        "--font",
        metavar="NAME",
        help="font name (must be installed on the device)",
    )
    p_set.add_argument(
        "--font-color",
        dest="font_color",
        metavar="COLOR",
        help="default font color as #RRGGBB hex string",
    )
    p_set.add_argument(
        "--row-spacing-ratio",
        type=float,
        dest="row_spacing_ratio",
        metavar="RATIO",
        help="row gap as a fraction of cell height (e.g. 0.15)",
    )
    p_set.add_argument(
        "--character-theme",
        dest="character_theme",
        choices=["Plain", "Backlit"],
        metavar="THEME",
        help="character theme: Plain or Backlit",
    )
    p_set.add_argument(
        "--board-color",
        dest="board_color",
        metavar="COLOR",
        help="board background color as #RRGGBB hex string",
    )
    p_set.add_argument(
        "--flap-color",
        dest="flap_color",
        metavar="COLOR",
        help="flap/cell background color as #RRGGBB hex string",
    )
    p_set.add_argument(
        "--columns",
        metavar="FILE",
        help="path to a JSON file containing a column definition array",
    )
    p_set.add_argument(
        "--columns-clear",
        action="store_true",
        dest="columns_clear",
        default=False,
        help="clear column definitions, returning to single-column mode",
    )
    p_set.add_argument(
        "--show-startup-hint",
        dest="show_startup_hint",
        type=lambda v: v.lower() not in ("false", "0", "no"),
        metavar="BOOL",
        help="show startup hint: true or false",
    )
    p_set.add_argument(
        "--header-image",
        dest="header_image",
        metavar="PATH",
        help='path to header image file (PNG/JPEG); pass "" to clear',
    )
    p_set.add_argument(
        "--header-height",
        dest="header_height",
        type=float,
        metavar="N",
        help="header band height in points (0 disables it)",
    )
    p_set.add_argument(
        "--header-align",
        dest="header_align",
        choices=["left", "center", "right"],
        metavar="ALIGN",
        help="header image alignment: left, center, or right",
    )
    p_set.add_argument(
        "--footer-image",
        dest="footer_image",
        metavar="PATH",
        help='path to footer image file (PNG/JPEG); pass "" to clear',
    )
    p_set.add_argument(
        "--footer-height",
        dest="footer_height",
        type=float,
        metavar="N",
        help="footer band height in points (0 disables it)",
    )
    p_set.add_argument(
        "--footer-align",
        dest="footer_align",
        choices=["left", "center", "right"],
        metavar="ALIGN",
        help="footer image alignment: left, center, or right",
    )

    # ---- images ----
    p_img = sub.add_parser("images", help="manage images in the board's image library")
    img_sub = p_img.add_subparsers(dest="images_command", required=True)
    img_sub.add_parser("list", help="list uploaded image labels")
    p_img_del = img_sub.add_parser("delete", help="delete one image by label")
    p_img_del.add_argument("label", help="image label to delete (case-insensitive)")
    img_sub.add_parser("clear", help="delete all images from the library")

    # ---- theme ----
    p_theme = sub.add_parser("theme", help="list or apply a color theme")
    theme_sub = p_theme.add_subparsers(dest="theme_command", required=True)
    theme_sub.add_parser("list", help="print available themes")
    p_apply = theme_sub.add_parser("apply", help="apply a theme by name (or interactively)")
    p_apply.add_argument(
        "name",
        nargs="?",
        metavar="NAME",
        help="theme name or substring (omit for interactive picker)",
    )

    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = build_parser()
    args = parser.parse_args()
    boards = load_config(Path(args.config))

    ok = True

    if args.command == "message":
        ok = run_on_boards(boards, cmd_message, args)
    elif args.command == "clear":
        ok = run_on_boards(boards, cmd_clear, args)
    elif args.command == "status":
        ok = run_on_boards(boards, cmd_status, args)
    elif args.command == "config":
        if args.config_command == "get":
            ok = run_on_boards(boards, cmd_config_get, args)
        elif args.config_command == "reset":
            ok = run_on_boards(boards, cmd_config_reset, args)
        elif args.config_command == "set":
            ok = run_on_boards(boards, cmd_config_set, args)
        elif args.config_command in ("save", "restore"):
            base = Path(args.file)
            multi = len(boards) > 1
            board_files = {
                b["url"]: (_board_file_path(base, b["url"]) if multi else base)
                for b in boards
            }
            if args.config_command == "save":
                ok = run_on_boards(boards, lambda b, _: cmd_config_save(b, board_files[b["url"]]), args)
            else:
                ok = run_on_boards(boards, lambda b, _: cmd_config_restore(b, board_files[b["url"]]), args)
    elif args.command == "images":
        if args.images_command == "list":
            ok = run_on_boards(boards, cmd_images_list, args)
        elif args.images_command == "delete":
            ok = run_on_boards(boards, cmd_images_delete, args)
        elif args.images_command == "clear":
            ok = run_on_boards(boards, cmd_images_clear, args)
    elif args.command == "theme":
        if args.theme_command == "list":
            cmd_theme_list(args, boards)
        elif args.theme_command == "apply":
            # Resolve theme interactively once, then apply to all boards in parallel.
            themes = load_themes()
            if args.name:
                needle = args.name.lower()
                matches = [t for t in themes if needle in t["name"].lower()]
                if not matches:
                    sys.exit(f'No theme matching "{args.name}". Run `flappyboard theme list` to see options.')
                if len(matches) > 1:
                    names = ", ".join(f'"{t["name"]}"' for t in matches)
                    sys.exit(f'Ambiguous name "{args.name}" matches: {names}')
                theme = matches[0]
            else:
                print("\nAvailable themes:\n")
                for i, t in enumerate(themes, 1):
                    print(f"  {i}. {t['name']}")
                    print(f"     {t['description']}")
                    print(f"     board={t['board_color']}  flap={t['flap_color']}  text={t['default_font_color']}")
                    print()
                while True:
                    try:
                        raw = input(f"Pick a theme [1-{len(themes)}]: ").strip()
                        choice = int(raw)
                        if 1 <= choice <= len(themes):
                            theme = themes[choice - 1]
                            break
                    except (ValueError, EOFError):
                        pass
                    print(f"  Please enter a number between 1 and {len(themes)}.")

            # Themes use the nested config format
            payload = {
                "board": {
                    "background_color": theme["board_color"],
                    "body": {
                        "flap_color": theme["flap_color"],
                        "font_default": {
                            "color": theme["default_font_color"],
                        },
                    },
                }
            }
            print(f'Applying "{theme["name"]}"...')
            ok = run_on_boards(boards, cmd_theme_apply, payload)

    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
