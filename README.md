# Jokić PRA Tracker

An X (Twitter) bot that tracks Nikola Jokić's **Points + Rebounds + Assists (PRA)** betting line for every Denver Nuggets game and posts whether he went over or under.

For each game it:

1. **Before tip-off** (about 5 minutes out), fetches Jokić's DraftKings PRA line and tweets it.
2. **After the game**, pulls his final box score, grades the result against the line it tweeted, and posts **OVER ✅ / UNDER ❌ / PUSH ➖** with the running season record. If he doesn't play, the line is marked void.

Example result tweet:

```
Final: Jokić 32 pts / 10 reb / 11 ast = 53 PRA
Line: 46.5 → OVER ✅

2026-27 season: 2 Over | 5 Under (29% Overs)
#Jokić #Jokic #Joker #JokićPRA #JokicPRA #JokerPRA #Nuggets
```

## Tech stack

- **Python 3** with [`requests`](https://pypi.org/project/requests/) and [`tweepy`](https://pypi.org/project/tweepy/)
- **[The Odds API](https://the-odds-api.com/) (v4)** for the Nuggets schedule and DraftKings odds, market `player_points_rebounds_assists`
- **[Highlightly NBA API](https://highlightly.net/nba-api/)** (free Basic plan, 100 requests/day) for game matching and final box scores
- **X API v2 via tweepy**, using OAuth 1.0a user-context authentication
- **[ntfy.sh](https://ntfy.sh/)** for free phone alerts when stats can't be fetched

## How it works

The bot runs as a long-lived loop that checks every 30 seconds. It refreshes the schedule hourly, or every few minutes when a game is close, so delays and tip-time changes are picked up. It saves its progress to `state.json`, which holds tracked games, the line it tweeted, results and the season record. That lets it restart at any time without double-posting or double-counting a result. If a tweet fails, it retries the post alone; the grading isn't redone.

After the game it checks for the final box score every 5 minutes for the first hour, then every 30 minutes, then hourly, so a long outage stays well inside the free plan's daily request limit. Each failure is logged as a single line. If stats keep failing for an hour, it sends a phone alert (and another when they recover). If a game still can't be graded 48 hours after tip, it stops and alerts that the game needs grading by hand.

The schedule comes from The Odds API, which lists games only about 1-2 days ahead. If it drops a game and relists it under a new ID, the bot keeps the entry it already has, so there's no second pre-game tweet. As a safety net, each morning the bot asks Highlightly whether the Nuggets play that day. If The Odds API still hasn't listed that game 3 hours before tip, it sends an alert.

## Configuration

All settings come from environment variables. No keys are stored in the code.

| Variable | Purpose |
|---|---|
| `ODDS_API_KEY` | The Odds API key (required) |
| `HIGHLIGHTLY_API_KEY` | Highlightly NBA API key (required) |
| `NTFY_TOPIC` | ntfy.sh topic for phone alerts (optional; use a long random name, since anyone who knows it can read the alerts) |
| `X_API_KEY`, `X_API_SECRET`, `X_ACCESS_TOKEN`, `X_ACCESS_SECRET` | X app OAuth 1.0a credentials (only needed for live posting) |
| `DRY_RUN` | `1` (the default) prints tweets instead of posting them. `0` posts for real. |
| `STATE_PATH` | Where to save progress (default `./state.json`) |
| `STATUS_EMAIL_TO` | Where the daily status email goes (must be verified in the ntfy account) |
| `STATUS_NTFY_TOPIC` | ntfy topic used to send the status email (separate from `NTFY_TOPIC`, so the daily report doesn't ping the phone) |
| `STATUS_NTFY_TOKEN` | ntfy.sh access token; ntfy.sh only forwards email for signed-in accounts (free tier: 5 emails/day) |

## Running in dry-run mode

Dry-run is the default: tweets and alerts are printed to the console and nothing is posted. Only the Odds API and Highlightly keys are required.

```bash
pip install -r requirements.txt
```

macOS / Linux:

```bash
export ODDS_API_KEY="your-odds-api-key"
export HIGHLIGHTLY_API_KEY="your-highlightly-key"
python jokic_pra_bot.py
```

Windows PowerShell:

```powershell
$env:ODDS_API_KEY = "your-odds-api-key"
$env:HIGHLIGHTLY_API_KEY = "your-highlightly-key"
python jokic_pra_bot.py
```

The first log line confirms the mode: `Starting. DRY_RUN=True`. Leave it running through a Nuggets game to see the pre-game and result tweets. Stop it with Ctrl+C.

To post for real, also set the four X variables and `DRY_RUN=0`. The X app needs **Read and write** permission.

## Deployment

In production it runs 24/7 on a **DigitalOcean Droplet** (Ubuntu 24.04) as a **systemd service**:

- The code and a Python virtual environment live in `/opt/jokic-pra-bot`, owned by a dedicated low-privilege `jokic` user.
- Credentials are loaded from a root-only environment file (`/etc/jokic-pra-bot.env`, permissions `600`) through systemd's `EnvironmentFile`.
- `Restart=always` with a 30-second delay restarts the bot after a crash. The service is enabled, so it also starts on boot.
- Logs are kept by journald: `journalctl -u jokic-pra-bot`.

The unit file is in [`deploy/jokic-pra-bot.service`](deploy/jokic-pra-bot.service).

### Daily status email

[`status_email.py`](status_email.py) sends a plain-text status email every day at 6:00 AM Eastern. The subject is `[Status] Jokic PRA bot - OK`, or `- ATTENTION` if anything failed in the last 24 hours. The body covers service status and uptime, games and tweets in the last 24 hours (and any skipped tweets with the reason), errors, the last successful post, the season record and the next game.

It runs from its own systemd timer ([`deploy/jokic-pra-status.timer`](deploy/jokic-pra-status.timer) and [`.service`](deploy/jokic-pra-status.service)), not from the bot, so the email still goes out (reporting the service as stopped) if the bot has crashed. The bot appends errors and skipped tweets to `events.jsonl` (kept 14 days), and the script reads that file along with `state.json`, systemd and the journal. It's sent through [ntfy's email forwarding](https://docs.ntfy.sh/publish/#e-mail-notifications) over HTTPS, because DigitalOcean blocks outgoing SMTP ports on droplets. If the email can't be sent, it falls back to an ntfy phone alert.

```bash
python status_email.py --print   # build the email and print it without sending
```

## Not in this repo

- **API keys and tokens.** Supply them as environment variables.
- **`state.json`.** It's created at runtime and holds the live season record.
