#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""
commits — Fetch recent GitHub commit messages and display on a FlappyBoard.

Fetches the latest commit from a GitHub org or list of repos and sends it to
the display via layout.py + flappyboard.py.  In --loop mode, polls continuously and
shows each new commit as it arrives.

Usage:
  commits.py --org myorg
  commits.py --repo owner/repo1 --repo owner/repo2
  commits.py --org myorg --loop --interval 120
  commits.py --org myorg --no-layout      # skip LLM formatting
  commits.py --org myorg --stdout         # print to stdout instead of sending

Environment:
  GITHUB_TOKEN    Personal access token (optional, increases rate limit to 5000/hr)
"""

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
from pathlib import Path

GITHUB_API = "api.github.com"
HERE = Path(__file__).parent


# ---------------------------------------------------------------------------
# GitHub API
# ---------------------------------------------------------------------------

def github_get(path: str, token: str | None = None) -> list | dict:
    conn = http.client.HTTPSConnection(GITHUB_API)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "flappyboard-commits/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    body = resp.read()
    if resp.status == 401:
        raise RuntimeError("GitHub authentication failed — check GITHUB_TOKEN.")
    if resp.status == 403:
        data = json.loads(body)
        msg = data.get("message", "")
        if "rate limit" in msg.lower():
            raise RuntimeError("GitHub API rate limit exceeded. Set GITHUB_TOKEN to raise it.")
        raise RuntimeError(f"GitHub API forbidden: {msg}")
    if resp.status == 404:
        raise RuntimeError(
            f"Not found: {path}\n"
            "  (If this is a private repo, set GITHUB_TOKEN with repo scope.)"
        )
    if resp.status not in (200,):
        raise RuntimeError(f"GitHub API error {resp.status} for {path}")
    return json.loads(body)


def get_org_repos(org: str, token: str | None) -> list[str]:
    """Return 'owner/repo' list sorted by most recently pushed, skipping archived repos."""
    # Use type=all when authenticated so private repos are included; fall back to
    # type=public for unauthenticated requests (which can't see private repos anyway).
    repo_type = "all" if token else "public"
    data = github_get(
        f"/orgs/{org}/repos?per_page=100&sort=pushed&direction=desc&type={repo_type}",
        token,
    )
    return [r["full_name"] for r in data if not r.get("archived") and not r.get("disabled")]


def get_latest_commit(repo: str, token: str | None) -> dict | None:
    """Return the latest commit from a repo's default branch, or None on error."""
    try:
        commits = github_get(f"/repos/{repo}/commits?per_page=1", token)
    except RuntimeError as e:
        print(f"  skipping {repo}: {e}", file=sys.stderr)
        return None
    if not commits:
        return None
    c = commits[0]
    return {
        "repo": repo,
        "sha": c["sha"][:7],
        "message": c["commit"]["message"].split("\n")[0].strip(),
        "author": c["commit"]["author"]["name"].strip(),
        "date": c["commit"]["author"]["date"],
    }


def fetch_newest_unseen(
    repos: list[str],
    token: str | None,
    seen: set[str],
    max_repos: int = 20,
) -> list[dict]:
    """
    Fetch the latest commit from each repo (capped at max_repos), return those
    whose SHA hasn't been seen yet, sorted newest-first by commit date.
    """
    candidates = []
    for repo in repos[:max_repos]:
        commit = get_latest_commit(repo, token)
        if commit and commit["sha"] not in seen:
            candidates.append(commit)
    candidates.sort(key=lambda c: c["date"], reverse=True)
    return candidates


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def format_commit(commit: dict) -> str:
    """Return a natural-language string describing the commit for layout.py."""
    repo_name = commit["repo"].split("/")[-1]
    return (
        f"{repo_name}: {commit['message']}\n"
        f"by {commit['author']} [{commit['sha']}]"
    )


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
        description="Fetch recent GitHub commits and display on FlappyBoard.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--org", metavar="ORG",
                        help="GitHub organization — fetches from all non-archived repos")
    source.add_argument("--repo", metavar="OWNER/REPO", action="append", dest="repos",
                        help="Specific repo (repeatable: --repo a/b --repo c/d)")

    parser.add_argument("--loop", action="store_true",
                        help="Poll continuously and display each new commit")
    parser.add_argument("--interval", type=int, default=60, metavar="SECS",
                        help="Poll interval when --loop is used (default: 60)")
    parser.add_argument("--max-repos", type=int, default=20, metavar="N",
                        help="Max repos to check per poll, most recently pushed first (default: 20)")
    parser.add_argument("--no-layout", dest="use_layout", action="store_false", default=True,
                        help="Skip LLM layout — send raw text via flappyboard message")
    parser.add_argument("--stdout", action="store_true",
                        help="Print formatted text to stdout instead of sending to display")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN")
    seen: set[str] = set()
    first_run = True

    while True:
        # Build repo list
        try:
            if args.org:
                repos = get_org_repos(args.org, token)
                if not repos:
                    print(f"No public repos found for org: {args.org}", file=sys.stderr)
                    if not args.loop:
                        sys.exit(1)
                    time.sleep(args.interval)
                    continue
            else:
                repos = args.repos
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            if not args.loop:
                sys.exit(1)
            time.sleep(args.interval)
            continue

        # Fetch new commits
        try:
            new_commits = fetch_newest_unseen(repos, token, seen, max_repos=args.max_repos)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            if not args.loop:
                sys.exit(1)
            time.sleep(args.interval)
            continue

        if not new_commits:
            if first_run:
                print("No commits found.", file=sys.stderr)
                if not args.loop:
                    sys.exit(0)
            first_run = False
            time.sleep(args.interval)
            continue

        commits_to_show = new_commits[:1]

        for commit in commits_to_show:
            seen.add(commit["sha"])
            text = format_commit(commit)

            if args.stdout:
                print(text)
            else:
                label = f"{commit['repo']} @ {commit['sha']}"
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
