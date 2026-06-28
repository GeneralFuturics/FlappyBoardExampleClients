# Flappy Board Example Clients

Example Python scripts for the [Flappy Board](https://apps.apple.com/app/flappy-board/id6745036529) app — a split-flap display simulator for iPhone, iPad, and Apple TV that exposes a local HTTPS REST API for programmatic control.

The full API reference is at [generalfuturics.com/flappyboard/developer](https://generalfuturics.com/flappyboard/developer).

## Requirements

- **Flappy Board** installed on an iPhone, iPad, or Apple TV on your local network
- **Amateur tier or above** purchased in-app to enable the API server
- **Python 3.11+** with [uv](https://docs.astral.sh/uv/) for dependency-free script execution (or plain `python3` if you install dependencies manually)

## Configuration

All scripts read board connection details from `~/.config/flappyboard/config.json`.

Find your device IP, bearer token, and TLS certificate fingerprint in Flappy Board Settings (long-press the board on iOS/iPadOS; press Play/Pause on tvOS).

**Single board:**
```json
{
  "url": "https://192.168.1.100:8443",
  "token": "YOUR_BEARER_TOKEN",
  "fingerprint": "aabbcc..."
}
```

**Multiple boards** (commands run in parallel across all):
```json
{
  "boards": [
    { "url": "https://192.168.1.100:8443", "token": "TOKEN_A" },
    { "url": "https://192.168.1.101:8443", "token": "TOKEN_B", "fingerprint": "aabbcc..." }
  ]
}
```

The `fingerprint` field is the SHA-256 hash of the device's TLS certificate (no colons), shown in Settings. It is optional but recommended for production use. Omitting it skips certificate verification.

## Scripts

### `flappyboard.py` — Core CLI

The primary command-line client. Sends messages, manages board configuration, and applies color themes. All other scripts import from this module.

```sh
# Send a message
flappyboard.py message "Hello World"
flappyboard.py message --center "Gate 12\nBoarding"
echo "Hello" | flappyboard.py message

# Board control
flappyboard.py clear
flappyboard.py status

# Configuration
flappyboard.py config get
flappyboard.py config set --rows 6 --flip-speed 1.5
flappyboard.py config set --board-color "#1A0A00" --flap-color "#2A1500"
flappyboard.py config set --header-image logo.png --header-height 80
flappyboard.py config save board.json     # back up current config
flappyboard.py config restore board.json  # restore from backup
flappyboard.py config reset               # reset to device defaults

# Themes
flappyboard.py theme list
flappyboard.py theme apply "Airport White"

# Image library
flappyboard.py images list
flappyboard.py images delete AA
flappyboard.py images clear
```

Run `flappyboard.py --help` or `flappyboard.py <command> --help` for full options.

---

### `layout.py` — LLM-Powered Message Formatter

Reads a text message from stdin or an argument, queries the board's current dimensions, and uses an Anthropic model to lay it out optimally across the board's rows and columns — with color markup if appropriate.

Designed to be piped between a data source and `flappyboard.py message`.

```sh
echo "Standup at 3pm in conf room B" | python layout.py | flappyboard.py message
python layout.py "Flight AA123 to LAX delayed 45 min" | flappyboard.py message

# Offline — specify dimensions manually
python layout.py --rows 4 --cols 20 "Some message"
```

**Requires:** `ANTHROPIC_API_KEY` environment variable.

---

### `weather.py` — Current Weather

Fetches current conditions for any location using the free [Open-Meteo](https://open-meteo.com) API (no API key required) and prints a formatted summary to stdout for piping to `layout.py`.

```sh
weather.py "New York" | layout.py | flappyboard.py message
weather.py "London" --units metric | layout.py | flappyboard.py message

# Live loop: updates when conditions change
weather.py "Tokyo" --loop --interval 300 | layout.py | flappyboard.py message

# Supply coordinates directly
weather.py --lat 48.85 --lon 2.35 | layout.py | flappyboard.py message
```

---

### `flights.py` — Live Flight Departures

Displays a live airline departure board with airline logos, flight numbers, destinations, times, and status. Uses the [AviationStack API](https://aviationstack.com) (free tier: 500 requests/month).

Configures the board with a multi-column layout (logo | flight | destination | time | status) and uploads airline logos automatically.

```sh
flights.py PHL                         # Philadelphia departures
flights.py JFK --count 8
flights.py LAX --loop --interval 60    # refresh every minute
flights.py --mock                      # demo with fake data, no API key needed

# Logo management
flights.py JFK --upload-logos ./logos/ # upload your own PNGs (filename = IATA code)
flights.py --generate-logos            # upload auto-generated placeholder logos
```

**Requires:** `AVIATIONSTACK_KEY` environment variable (or `--api-key`). Needs `Pillow` for logo generation (`uv` installs it automatically).

---

### `trains.py` — Amtrak Departures

Shows upcoming Amtrak departures for any station using the [Amtraker API](https://api.amtraker.com) — a free, public real-time tracking proxy. No API key required.

```sh
trains.py "New York Penn Station"
trains.py NYP                          # station code
trains.py "Chicago Union Station" --count 6
trains.py BOS --loop --interval 120
trains.py --list-stations              # print all station codes
```

---

### `clock.py` — Live Clock

Configures the board as a 4-column clock (HH : MM AM/PM) using Impact font and updates every minute. Restores the previous board configuration on exit.

```sh
clock.py
clock.py --no-restore    # leave the clock layout in place after exit
clock.py --loop-interval 5
```

---

### `bluesky.py` — Bluesky Social Posts

Fetches posts from a Bluesky user, keyword search, or custom feed and sends each new post to the board. Tracks seen posts to avoid repeats in loop mode.

```sh
bluesky.py --handle @someone.bsky.social
bluesky.py --search "#flappyboard"
bluesky.py --feed at://did:plc:.../app.bsky.feed.generator/whats-hot
bluesky.py --handle @news.bsky.social --loop --interval 60 --no-reposts
```

**Optional:** Set `BLUESKY_HANDLE` and `BLUESKY_APP_PASSWORD` to authenticate (required for private content; also raises API rate limits).

---

### `commits.py` — GitHub Commit Feed

Fetches the latest commits from a GitHub org or list of repositories and displays each new commit as it arrives. Uses `layout.py` to format commit messages for the board.

```sh
commits.py --org myorg
commits.py --repo owner/repo1 --repo owner/repo2
commits.py --org myorg --loop --interval 120
commits.py --org myorg --no-layout    # skip LLM formatting
```

**Optional:** `GITHUB_TOKEN` for higher rate limits (5000 req/hr vs. 60 unauthenticated).

---

### `pagerduty.py` — PagerDuty Incidents

Polls PagerDuty for triggered and acknowledged incidents and sends each new incident to the board. Optionally displays an all-clear message when the queue is empty.

```sh
pagerduty.py
pagerduty.py --loop --interval 60
pagerduty.py --all-clear    # show "ALL CLEAR" when no incidents
```

**Requires:** `PAGERDUTY_TOKEN` environment variable (REST API v2 token from My Profile → User Settings → API Access).

---

### `slack.py` — Slack Channel Digest

Fetches recent messages from a Slack channel, uses an Anthropic model to summarize the discussion into a board-sized digest, and sends it to the display. In loop mode, re-polls on a timer and only posts when new activity is detected.

```sh
slack.py --channel general
slack.py --channel engineering --hours 4
slack.py --channel ops --loop --interval 300
```

**Requires:** `SLACK_BOT_TOKEN` (scopes: `channels:read`, `channels:history`, `users:read`) and `ANTHROPIC_API_KEY`.

---

### `schedule.py` — macOS Calendar

Reads today's events from the macOS Calendar app (supports iCloud, Google, Exchange — any calendar connected to the system) using EventKit via a compiled Swift helper. Highlights if you are currently in a meeting and lists upcoming events chronologically.

```sh
schedule.py                         # one-shot: today's remaining schedule
schedule.py --loop                  # update every minute
schedule.py --lookahead 8           # hours ahead to include (default: 8)
schedule.py --calendars "Work,Home" # restrict to specific calendars
```

**Note:** First run may prompt for Calendar access in System Settings → Privacy.

---

## Running the scripts

The scripts use [uv](https://docs.astral.sh/uv/) inline script metadata to declare their own dependencies — no virtualenv setup needed:

```sh
uv run python/flights.py --mock
uv run python/weather.py "Chicago"
```

Or make them executable and run directly:

```sh
chmod +x python/*.py
python/weather.py "Chicago" | python/layout.py | python/flappyboard.py message
```

## License

MIT — see [LICENSE](LICENSE).
