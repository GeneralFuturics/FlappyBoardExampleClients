#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""
bluesky — Fetch posts from Bluesky and display on a FlappyBoard.

Supports three sources: a user's profile feed, a keyword/hashtag search, or a
custom feed generator URI.  Authenticates when credentials are supplied via
environment variables (required for private content; also raises rate limits).

In --loop mode, polls continuously and shows each new post as it arrives,
tracking seen post URIs to avoid repeats.

Usage:
  bluesky.py --handle @someone.bsky.social
  bluesky.py --handle someone.bsky.social
  bluesky.py --search "#flappyboard"
  bluesky.py --feed at://did:plc:.../app.bsky.feed.generator/whats-hot
  bluesky.py --handle @news.bsky.social --loop --interval 60 --no-reposts
  bluesky.py --search "breaking news" --stdout
  bluesky.py --handle @me.bsky.social --no-layout

Environment:
  BLUESKY_HANDLE        Your Bluesky handle (e.g. you.bsky.social) — enables auth
  BLUESKY_APP_PASSWORD  App password from Settings › App Passwords — enables auth

Note: access tokens expire after ~2 hours; restart the script for long-running
loops to re-authenticate.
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

HERE = Path(__file__).parent

PUBLIC_HOST = "public.api.bsky.app"
AUTH_HOST = "bsky.social"


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _get(host: str, path: str, token: str | None = None) -> dict:
    conn = http.client.HTTPSConnection(host, timeout=10)
    headers = {"Accept": "application/json", "User-Agent": "flappyboard-bluesky/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
    finally:
        conn.close()
    if resp.status == 401:
        raise RuntimeError(
            "Bluesky authentication failed — check BLUESKY_HANDLE and BLUESKY_APP_PASSWORD."
        )
    if resp.status == 400:
        try:
            msg = json.loads(body).get("message", body.decode())
        except Exception:
            msg = body.decode()
        raise RuntimeError(f"Bluesky API error: {msg}")
    if resp.status != 200:
        raise RuntimeError(f"HTTP {resp.status} from {host}{path}")
    return json.loads(body)


def _post_json(host: str, path: str, payload: dict) -> dict:
    body = json.dumps(payload).encode()
    conn = http.client.HTTPSConnection(host, timeout=10)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "flappyboard-bluesky/1.0",
        "Content-Length": str(len(body)),
    }
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
    finally:
        conn.close()
    if resp.status != 200:
        try:
            msg = json.loads(data).get("message", data.decode())
        except Exception:
            msg = data.decode()
        raise RuntimeError(f"HTTP {resp.status}: {msg}")
    return json.loads(data)


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def create_session(handle: str, app_password: str) -> str:
    """Authenticate with an app password and return an access JWT."""
    result = _post_json(
        AUTH_HOST,
        "/xrpc/com.atproto.server.createSession",
        {"identifier": handle.lstrip("@"), "password": app_password},
    )
    return result["accessJwt"]


# ---------------------------------------------------------------------------
# Feed fetching
# ---------------------------------------------------------------------------

def _normalize_handle(handle: str) -> str:
    return handle.lstrip("@")


def fetch_author_feed(handle: str, token: str | None, limit: int = 20) -> list[dict]:
    """Return feed items (posts + reposts) from a user's profile."""
    qs = urllib.parse.urlencode({"actor": handle, "limit": limit})
    host = AUTH_HOST if token else PUBLIC_HOST
    data = _get(host, f"/xrpc/app.bsky.feed.getAuthorFeed?{qs}", token)
    return data.get("feed", [])


def fetch_search(query: str, token: str | None, limit: int = 20) -> list[dict]:
    """Return posts matching a search query, wrapped in feed-item shape."""
    qs = urllib.parse.urlencode({"q": query, "limit": limit, "sort": "latest"})
    host = AUTH_HOST if token else PUBLIC_HOST
    data = _get(host, f"/xrpc/app.bsky.feed.searchPosts?{qs}", token)
    # searchPosts returns bare post objects; normalise to feed-item shape
    return [{"post": p} for p in data.get("posts", [])]


def fetch_feed(feed_uri: str, token: str | None, limit: int = 20) -> list[dict]:
    """Return feed items from a custom feed generator."""
    qs = urllib.parse.urlencode({"feed": feed_uri, "limit": limit})
    host = AUTH_HOST if token else PUBLIC_HOST
    data = _get(host, f"/xrpc/app.bsky.feed.getFeed?{qs}", token)
    return data.get("feed", [])


def _is_repost(item: dict) -> bool:
    return "reasonRepost" in item.get("reason", {}).get("$type", "")


def extract_unseen_posts(
    items: list[dict],
    seen: set[str],
    skip_reposts: bool,
) -> list[dict]:
    """
    Filter feed items to posts not yet seen, optionally excluding reposts.
    Returns normalised post dicts sorted newest-first by indexedAt.
    """
    results = []
    for item in items:
        if skip_reposts and _is_repost(item):
            continue
        post = item.get("post", {})
        uri = post.get("uri", "")
        if not uri or uri in seen:
            continue
        text = post.get("record", {}).get("text", "").strip()
        if not text:
            continue
        results.append({
            "uri": uri,
            "handle": post.get("author", {}).get("handle", "unknown"),
            "display_name": post.get("author", {}).get("displayName", ""),
            "text": text,
            "indexed_at": post.get("indexedAt", ""),
        })
    # indexedAt is ISO-8601, so lexicographic sort gives newest-first
    results.sort(key=lambda p: p["indexed_at"], reverse=True)
    return results


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def format_post(post: dict) -> str:
    """Return a natural-language description suitable for layout.py."""
    handle = post["handle"]
    display = post["display_name"]
    # Collapse internal newlines to double-space so layout.py sees one block
    text = post["text"].replace("\n", "  ")
    author = (
        f"{display} (@{handle})"
        if display and display.lower() != handle.lower()
        else f"@{handle}"
    )
    return f"{author}\n{text}"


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
        description="Fetch Bluesky posts and display on FlappyBoard.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  bluesky.py --handle @someone.bsky.social
  bluesky.py --search "#flappyboard"
  bluesky.py --feed at://did:plc:.../app.bsky.feed.generator/whats-hot
  bluesky.py --handle @news.bsky.social --loop --interval 60 --no-reposts
  bluesky.py --search "breaking news" --stdout

environment:
  BLUESKY_HANDLE        Your handle (e.g. you.bsky.social) — enables auth
  BLUESKY_APP_PASSWORD  App password (Settings › App Passwords) — enables auth
        """,
    )

    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--handle", metavar="HANDLE",
        help="Bluesky handle to fetch posts from (@ prefix optional)",
    )
    source.add_argument(
        "--search", metavar="QUERY",
        help='Search query or hashtag (e.g. "#bluesky" or "breaking news")',
    )
    source.add_argument(
        "--feed", metavar="AT_URI",
        help="Custom feed generator URI (at://did:plc:.../app.bsky.feed.generator/...)",
    )

    parser.add_argument(
        "--no-reposts", dest="skip_reposts", action="store_true",
        help="Skip reposts; show only original posts",
    )
    parser.add_argument(
        "--loop", action="store_true",
        help="Poll continuously and display each new post as it arrives",
    )
    parser.add_argument(
        "--interval", type=int, default=60, metavar="SECS",
        help="Poll interval when --loop is used (default: 60)",
    )
    parser.add_argument(
        "--no-layout", dest="use_layout", action="store_false", default=True,
        help="Skip LLM layout — send raw text directly via flappyboard message",
    )
    parser.add_argument(
        "--stdout", action="store_true",
        help="Print formatted text to stdout instead of sending to the display",
    )
    args = parser.parse_args()

    # Authenticate if both credentials are present
    bsky_handle = os.environ.get("BLUESKY_HANDLE")
    bsky_password = os.environ.get("BLUESKY_APP_PASSWORD")
    token: str | None = None

    if bsky_handle and bsky_password:
        print(f"Authenticating as {bsky_handle} …", file=sys.stderr)
        try:
            token = create_session(bsky_handle, bsky_password)
            print("Authenticated.", file=sys.stderr)
        except RuntimeError as e:
            print(f"Auth failed: {e}", file=sys.stderr)
            sys.exit(1)
    elif bsky_handle or bsky_password:
        print(
            "warning: set both BLUESKY_HANDLE and BLUESKY_APP_PASSWORD to enable auth",
            file=sys.stderr,
        )

    if args.search and not token:
        print(
            "warning: --search requires authentication on the public API.\n"
            "Set BLUESKY_HANDLE and BLUESKY_APP_PASSWORD, or use --handle / --feed instead.",
            file=sys.stderr,
        )

    seen: set[str] = set()
    first_run = True

    while True:
        try:
            if args.handle:
                items = fetch_author_feed(_normalize_handle(args.handle), token)
            elif args.search:
                items = fetch_search(args.search, token)
            else:
                items = fetch_feed(args.feed, token)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            if not args.loop:
                sys.exit(1)
            time.sleep(args.interval)
            continue

        posts = extract_unseen_posts(items, seen, skip_reposts=args.skip_reposts)

        if not posts:
            if first_run:
                print("No posts found.", file=sys.stderr)
                if not args.loop:
                    sys.exit(0)
            first_run = False
            time.sleep(args.interval)
            continue

        # Show one post per poll to avoid flooding the display
        for post in posts[:1]:
            seen.add(post["uri"])
            text = format_post(post)

            if args.stdout:
                print(text)
            else:
                preview = post["text"][:60].replace("\n", " ")
                print(f"Displaying: @{post['handle']}: {preview}", file=sys.stderr)
                rc = send_to_display(text, use_layout=args.use_layout)
                if rc != 0 and not args.loop:
                    sys.exit(rc)

        first_run = False

        if not args.loop:
            break

        time.sleep(args.interval)


if __name__ == "__main__":
    main()
