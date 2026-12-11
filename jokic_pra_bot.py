#!/usr/bin/env python3
"""
Jokic PRA Tracker
-----------------
Long-running bot that, for every Denver Nuggets game:
  1. Tweets Jokic's DraftKings Points+Rebounds+Assists line ~5 min before tip.
  2. Checks Highlightly's NBA box score after the game and tweets OVER / UNDER / PUSH
     vs. the line from that pre-game tweet, plus the season-long running record.

Environment variables
  ODDS_API_KEY           The Odds API key (the-odds-api.com)
  HIGHLIGHTLY_API_KEY    Highlightly NBA API key (free Basic plan: 100 requests/day)
  X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_SECRET   X app OAuth 1.0a creds
  NTFY_TOPIC             Optional ntfy.sh topic for phone alerts when stats keep failing
  DRY_RUN                "1" (default) logs tweets instead of posting. Set "0" to go live.
  STATE_PATH             Where to persist state (default ./state.json)
  EVENTS_PATH            Error / skipped-tweet log read by status_email.py (default events.jsonl next to state)
"""
import json
import logging
import os
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# ----------------------------------------------------------------- config ---
ODDS_API_KEY = os.environ.get("ODDS_API_KEY", "")
HIGHLIGHTLY_API_KEY = os.environ.get("HIGHLIGHTLY_API_KEY", "").strip()
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
STATE_PATH = Path(os.environ.get("STATE_PATH", "state.json"))
EVENTS_PATH = Path(os.environ.get("EVENTS_PATH") or STATE_PATH.with_name("events.jsonl"))
EVENTS_KEEP_DAYS = 14

BOOK = "draftkings"
MARKET = "player_points_rebounds_assists"   # Odds API market key for PRA
PLAYER_NAME = "nikola jokic"                # compared after accent-stripping
TEAM_NAME = "Denver Nuggets"
HASHTAGS = "#Jokić #Jokic #Joker #JokićPRA #JokicPRA #JokerPRA #Nuggets"   # last line of every tweet

ODDS_BASE = "https://api.the-odds-api.com/v4"
HL_BASE = "https://nba.highlightly.net"     # key goes in the x-rapidapi-key header
# Highlightly files games under the Denver-local date. UTC-7 gives the right date
# all year (games never tip within an hour of local midnight), with no tz database.
HL_DATE_OFFSET = timedelta(hours=7)
NTFY_BASE = "https://ntfy.sh"

TICK_SECONDS = 30
PRE_TWEET_MINUTES = 5          # tweet the line this many minutes before tip
POLL_AFTER_TIP_MINUTES = 100   # start checking the box score this long after tip
GIVE_UP_HOURS = 48             # stop trying to grade this long after tip (and send an alert)
ALERT_AFTER_MINUTES = 60       # alert once stats requests have failed this long in a row
SOON_MINUTES = 90              # a game tipping within this window counts as "soon"
SOON_REFRESH_MINUTES = 3       # schedule refresh interval while a game is soon
DUPLICATE_WINDOW_HOURS = 6     # a "new" game vs the same opponent this close to a tracked one is the same game
DAILY_CHECK_HOUR_MT = 8        # daily schedule check from this hour, Denver time
UNTRACKED_ALERT_HOURS = 3      # alert if today's game still isn't listed this long before tip

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("jokic-pra")


# ------------------------------------------------------------------ utils ---
def now_utc():
    return datetime.now(timezone.utc)


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def norm(s):
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower().strip()


def season_label(dt):
    start = dt.year if dt.month >= 8 else dt.year - 1
    return f"{start}-{str(start + 1)[-2:]}"


def fmt_price(p):
    return "n/a" if p is None else f"{int(p):+d}"


def due(game, key, seconds):
    """Simple per-game rate limiter."""
    last = game.get(key)
    if last and (now_utc() - parse_ts(last)).total_seconds() < seconds:
        return False
    game[key] = now_utc().isoformat()
    return True


def grade_interval_seconds(elapsed):
    """How often to check for the final box score, given time since checking began.

    Every 5 minutes for the first hour (a normal game ends in that window), then
    every 30 minutes until 6 hours, then hourly, so a long outage or a postponed
    game can't burn through the 100 requests/day on the free plan.
    """
    if elapsed < timedelta(hours=1):
        return 5 * 60
    if elapsed < timedelta(hours=6):
        return 30 * 60
    return 60 * 60


def short_err(e):
    """One-line description of an exception, for the log and alerts."""
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code}"
    return f"{type(e).__name__}: {str(e)[:150]}"


# ------------------------------------------------------------- event log ---
# One JSON object per line, read by status_email.py for the daily status email.
def record_event(kind, **fields):
    """Append an event ("error" or "skipped"). Never raises."""
    try:
        with EVENTS_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now_utc().isoformat(), "kind": kind, **fields}) + "\n")
    except Exception as e:
        log.warning("Could not write event log: %s", short_err(e))


def note_error(source, err):
    """Log an error event once per exception, even if it's caught again further up."""
    if getattr(err, "_noted", False):
        return
    try:
        err._noted = True
    except Exception:
        pass
    record_event("error", source=source, detail=short_err(err))


def note_skipped(game, which, reason):
    record_event("skipped", tweet=which, matchup=game.get("matchup", "?"), reason=reason)


def trim_events():
    """Drop events older than EVENTS_KEEP_DAYS. Never raises."""
    try:
        if not EVENTS_PATH.exists():
            return
        cutoff = now_utc() - timedelta(days=EVENTS_KEEP_DAYS)
        keep = []
        for line in EVENTS_PATH.read_text(encoding="utf-8").splitlines():
            try:
                if parse_ts(json.loads(line)["ts"]) >= cutoff:
                    keep.append(line)
            except Exception:
                continue
        tmp = EVENTS_PATH.with_suffix(".tmp")
        tmp.write_text("".join(l + "\n" for l in keep), encoding="utf-8")
        tmp.replace(EVENTS_PATH)
    except Exception as e:
        log.warning("Could not trim event log: %s", short_err(e))


# ------------------------------------------------------------------ state ---
def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"games": {}, "records": {}, "last_schedule": None}


def save_state(state):
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_PATH)


def record_for(state, season):
    return state["records"].setdefault(season, {"over": 0, "under": 0, "push": 0, "void": 0})


# ------------------------------------------------------------------ X/tweet --
def tweet(text):
    log.info("TWEET (%s):\n%s", "dry-run" if DRY_RUN else "live", text)
    if DRY_RUN:
        return True
    import tweepy
    # Fresh client per tweet: tweets are hours apart, and X drops idle
    # connections, so a reused one fails on the first post-game attempt.
    client = tweepy.Client(
        consumer_key=os.environ["X_API_KEY"],
        consumer_secret=os.environ["X_API_SECRET"],
        access_token=os.environ["X_ACCESS_TOKEN"],
        access_token_secret=os.environ["X_ACCESS_SECRET"],
    )
    try:
        client.create_tweet(text=text)
    except Exception as e:
        note_error("X API", e)
        raise
    finally:
        client.session.close()
    return True


def alert(message):
    """Phone alert via ntfy.sh (free, no account). Never raises; logs only in dry-run."""
    log.warning("ALERT: %s", message)
    if DRY_RUN or not NTFY_TOPIC:
        return
    try:
        r = requests.post(f"{NTFY_BASE}/{NTFY_TOPIC}", data=message.encode("utf-8"),
                          headers={"Title": "Jokic PRA bot"}, timeout=15)
        r.raise_for_status()
    except Exception as e:
        log.warning("Could not send alert: %s", short_err(e))
        note_error("ntfy phone alert", e)


# ------------------------------------------------------------- data sources --
def get_nuggets_events():
    """Upcoming/live NBA events (this endpoint does not use quota credits)."""
    r = requests.get(
        f"{ODDS_BASE}/sports/basketball_nba/events",
        params={"apiKey": ODDS_API_KEY, "dateFormat": "iso"},
        timeout=20,
    )
    r.raise_for_status()
    return [e for e in r.json() if TEAM_NAME in (e["home_team"], e["away_team"])]


def get_line(event_id):
    """Return {'line', 'over', 'under'} for Jokic PRA at DraftKings, or None."""
    r = requests.get(
        f"{ODDS_BASE}/sports/basketball_nba/events/{event_id}/odds",
        params={
            "apiKey": ODDS_API_KEY,
            "bookmakers": BOOK,
            "markets": MARKET,
            "oddsFormat": "american",
        },
        timeout=20,
    )
    r.raise_for_status()
    for bk in r.json().get("bookmakers", []):
        if bk["key"] != BOOK:
            continue
        for m in bk.get("markets", []):
            if m["key"] != MARKET:
                continue
            line = over = under = None
            for o in m.get("outcomes", []):
                if norm(o.get("description", "")) != PLAYER_NAME:
                    continue
                if o["name"] == "Over":
                    line, over = o.get("point"), o.get("price")
                elif o["name"] == "Under":
                    line = line if line is not None else o.get("point")
                    under = o.get("price")
            if line is not None:
                return {"line": line, "over": over, "under": under}
    return None


class StatsError(Exception):
    """The stats source answered, but not with something we can grade from."""


def hl_get(path, params=None):
    r = requests.get(f"{HL_BASE}{path}", headers={"x-rapidapi-key": HIGHLIGHTLY_API_KEY},
                     params=params, timeout=20)
    r.raise_for_status()
    return r.json(), r.headers.get("x-ratelimit-requests-remaining", "?")


def hl_nuggets_matches(denver_date):
    """Nuggets games Highlightly lists for a Denver-local date (1 request).

    Returns ([(match_id, tip, state_description), ...], requests_left_today).
    """
    data, left = hl_get("/matches", {"league": "NBA", "date": denver_date, "timezone": "America/Denver"})
    found = []
    for m in data.get("data") or []:
        teams = ((m.get("homeTeam") or {}).get("name", ""), (m.get("awayTeam") or {}).get("name", ""))
        if "Nuggets" in teams or TEAM_NAME in teams:
            found.append((m["id"], parse_ts(m["date"]), (m.get("state") or {}).get("description") or ""))
    return found, left


def find_hl_match(tip):
    """Find our game on Highlightly by Denver-local date + tip time (1 request).

    Returns (match_id, state_description, requests_left_today), or (None, None, left).
    """
    found, left = hl_nuggets_matches((tip - HL_DATE_OFFSET).strftime("%Y-%m-%d"))
    for match_id, hl_tip, desc in found:
        if abs((hl_tip - tip).total_seconds()) < 3 * 3600:
            return match_id, desc, left
    return None, None, left


def get_jokic_box(match_id):
    """Return Jokic's stats from a finished game (1 request), or None if he didn't play.

    Highlightly lists players who didn't play with no statistics. If Jokic is
    missing entirely, that's a data problem, not a DNP, so raise and retry.
    """
    data, _ = hl_get(f"/box-score/{match_id}")
    for side in data:
        for p in side.get("boxScores") or []:
            if norm((p.get("player") or {}).get("name", "")) != PLAYER_NAME:
                continue
            st = {s.get("name"): s.get("value") for s in p.get("statistics") or []}
            if not st.get("Total Minutes Played"):
                return None
            return {
                "pts": int(st["Total Points Scored"]),
                "reb": int(st["Total Rebounds"]),
                "ast": int(st["Total Assists"]),
            }
    raise StatsError("Jokic not in the box score yet")


# ----------------------------------------------------------------- tweets ---
def pre_game_text(game, ln):
    return (
        f"\U0001F0CF Jokić PRA line tonight: {ln['line']}\n"
        f"DraftKings: Over {fmt_price(ln['over'])} / Under {fmt_price(ln['under'])}\n"
        f"{game['matchup']} — tip in {PRE_TWEET_MINUTES} min.\n"
        f"{HASHTAGS}"
    )


def record_line(rec):
    s = f"{rec['over']} Over | {rec['under']} Under"
    if rec["push"]:
        s += f" | {rec['push']} Push"
    if rec.get("void"):
        s += f" | {rec['void']} Void"
    graded = rec["over"] + rec["under"]
    if graded:
        s += f" ({rec['over'] / graded:.0%} Overs)"
    return s


def post_game_text(game, stats, result, rec, season):
    pra = stats["pts"] + stats["reb"] + stats["ast"]
    icon = {"OVER": "\u2705", "UNDER": "\u274C", "PUSH": "\u2796"}[result]
    return (
        f"Final: Jokić {stats['pts']} pts / {stats['reb']} reb / {stats['ast']} ast "
        f"= {pra} PRA\n"
        f"Line: {game['posted']['line']} \u2192 {result} {icon}\n\n"
        f"{season} season: {record_line(rec)}\n"
        f"{HASHTAGS}"
    )


# ------------------------------------------------------------- game engine ---
def refresh_schedule(state):
    # Check hourly, but every few minutes when a game is close so a late delay
    # is caught before the pre-game tweet goes out.
    now = now_utc()
    tip_soon = any(
        not g["done"] and timedelta(0) < parse_ts(g["tip"]) - now <= timedelta(minutes=SOON_MINUTES)
        for g in state["games"].values()
    )
    interval = timedelta(minutes=SOON_REFRESH_MINUTES if tip_soon else 60)
    last = state.get("last_schedule")
    if last and (now - parse_ts(last)) < interval:
        return
    state["last_schedule"] = now.isoformat()
    for ev in get_nuggets_events():
        game = state["games"].get(ev["id"])
        if game:
            if not game["done"] and game["tip"] != ev["commence_time"]:
                log.info("Tip time changed for %s: %s -> %s", game["matchup"], game["tip"], ev["commence_time"])
                game["tip"] = ev["commence_time"]
            continue
        home = ev["home_team"] == TEAM_NAME
        opp = ev["away_team"] if home else ev["home_team"]
        matchup = f"Nuggets vs {opp}" if home else f"Nuggets @ {opp}"
        tip = parse_ts(ev["commence_time"])

        # The Odds API sometimes lists a game early, drops it, then relists it under
        # a new id. Adopt the entry we already have instead of tracking it twice
        # (which would mean two pre-game tweets).
        same = next((gid for gid, g in state["games"].items()
                     if not g["done"] and g["matchup"] == matchup
                     and abs(parse_ts(g["tip"]) - tip) <= timedelta(hours=DUPLICATE_WINDOW_HOURS)), None)
        if same:
            game = state["games"].pop(same)
            log.info("Game relisted under a new id: %s (%s -> %s), tip %s -> %s",
                     matchup, same[:8], ev["id"][:8], game["tip"], ev["commence_time"])
            game.update(event_id=ev["id"], tip=ev["commence_time"])
            state["games"][ev["id"]] = game
            continue

        state["games"][ev["id"]] = {
            "event_id": ev["id"],
            "tip": ev["commence_time"],
            "matchup": matchup,
            "done": False,
        }
        log.info("Tracking new game: %s at %s", matchup, ev["commence_time"])


def log_known_games(state):
    upcoming = sorted((g for g in state["games"].values() if not g["done"]), key=lambda g: g["tip"])
    listed = "; ".join(f"{g['matchup']} {parse_ts(g['tip']) - HL_DATE_OFFSET:%a %b %d %H:%M} MT"
                       for g in upcoming) or "none"
    log.info("Games listed by The Odds API so far: %s (it lists games about 1-2 days ahead, "
             "so this is not the full schedule)", listed)


def daily_check(state):
    """Once a day (from 8 AM Denver time): log known games, and ask Highlightly whether the
    Nuggets play today. If they do and The Odds API still hasn't listed the game 3 hours
    before tip, send one alert, since without a line there's nothing to tweet.
    """
    now = now_utc()
    today = (now - HL_DATE_OFFSET).strftime("%Y-%m-%d")
    chk = state.setdefault("daily_check", {})
    if chk.get("date") != today:
        if (now - HL_DATE_OFFSET).hour < DAILY_CHECK_HOUR_MT:
            return
        chk.clear()
        chk["date"] = today
        log_known_games(state)
        trim_events()
    if not chk.get("checked") and due(chk, "last_try", 3600):
        try:
            found, _ = hl_nuggets_matches(today)
        except Exception as e:
            log.warning("Daily schedule check failed: %s; retrying in 60 min", short_err(e))
            note_error("Highlightly (daily schedule check)", e)
            return
        chk["checked"] = True
        chk["tips"] = [t.isoformat() for _, t, _ in found]
        if found:
            log.info("Highlightly: Nuggets play today at %s",
                     ", ".join(f"{t - HL_DATE_OFFSET:%H:%M} MT" for _, t, _ in found))
    for t in chk.get("tips", []):
        tip = parse_ts(t)
        if t in chk.get("alerted", []) or now < tip - timedelta(hours=UNTRACKED_ALERT_HOURS) or now > tip:
            continue
        if not any(abs(parse_ts(g["tip"]) - tip) < timedelta(hours=3) for g in state["games"].values()):
            chk.setdefault("alerted", []).append(t)
            record_event("error", source="Schedule",
                         detail=f"today's game at {tip - HL_DATE_OFFSET:%H:%M} MT not listed by "
                                f"The Odds API {UNTRACKED_ALERT_HOURS}h before tip")
            alert(f"The Nuggets play today at {tip - HL_DATE_OFFSET:%H:%M} MT, but The Odds API "
                  f"hasn't listed the game, so no pre-game tweet is scheduled.")


def check_final_stats(game, tip):
    """Return (is_final, stats|None). stats None == DNP. Raises on any data problem."""
    match_id, state_desc, left = find_hl_match(tip)
    if not match_id:
        raise StatsError("game not found on Highlightly")
    game["hl_match_id"] = match_id
    if not state_desc.lower().startswith("finished"):
        log.info("%s not final yet (%s); %s stats requests left today",
                 game["matchup"], state_desc or "no state", left)
        return False, None
    return True, get_jokic_box(match_id)


def stats_failed(game, err, interval):
    """One log line per failure; one phone alert once failures have lasted an hour."""
    now = now_utc()
    since = parse_ts(game.setdefault("stats_fail_since", now.isoformat()))
    log.warning("Stats check for %s failed: %s; next try in %d min",
                game["matchup"], short_err(err), interval // 60)
    note_error("Box-score source (Highlightly)", err)
    if not game.get("stats_alerted") and now - since >= timedelta(minutes=ALERT_AFTER_MINUTES):
        game["stats_alerted"] = True
        alert(f"Stats for {game['matchup']} have failed for over an hour ({short_err(err)}). "
              f"Still retrying for up to {GIVE_UP_HOURS}h after tip.")


def stats_ok(game):
    game.pop("stats_fail_since", None)
    if game.pop("stats_alerted", False):
        alert(f"Stats for {game['matchup']} are working again.")


def process_game(state, game):
    now = now_utc()
    tip = parse_ts(game["tip"])
    until_tip = tip - now

    if now > tip + timedelta(hours=GIVE_UP_HOURS):
        if game.get("pre_posted"):
            what = "the result tweet never went out" if game.get("result") else "please grade it by hand"
            alert(f"Gave up on {game['matchup']} ({tip - HL_DATE_OFFSET:%b %d}) after {GIVE_UP_HOURS}h: {what}.")
            note_skipped(game, "post-game", f"gave up after {GIVE_UP_HOURS}h: "
                         + ("result tweet kept failing" if game.get("result") else "no final box score"))
        else:
            log.warning("Giving up on %s", game["matchup"])
        game["done"] = True
        return

    # 1) Pre-game tweet at T-5 min (retry once a minute until tip if no line yet)
    if (not game.get("pre_posted") and timedelta(0) < until_tip <= timedelta(minutes=PRE_TWEET_MINUTES)
            and due(game, "last_pre_try", 60)):
        try:
            ln = get_line(game["event_id"])
        except Exception as e:
            note_error("Odds API (line)", e)
            raise
        if ln:
            if tweet(pre_game_text(game, ln)):
                game["posted"] = ln  # graded against exactly what we tweeted
                game["pre_posted"] = True
                game["pre_posted_at"] = now_utc().isoformat()
        else:
            log.info("No DraftKings PRA line for Jokic yet")
    if not game.get("pre_posted") and until_tip <= timedelta(0) and not game.get("pre_skip_noted"):
        game["pre_skip_noted"] = True
        note_skipped(game, "pre-game", "no DraftKings PRA line for Jokic by tip" if game.get("last_pre_try")
                     else "bot made no attempt before tip (it was down, or the game was listed late)")

    # 2) Post-game grading. Stats checks back off (see grade_interval_seconds);
    #    once graded, a failed result tweet is retried every minute (no stats requests).
    grade_start = tip + timedelta(minutes=POLL_AFTER_TIP_MINUTES)
    interval = 60 if game.get("result") else grade_interval_seconds(now - grade_start)
    if now >= grade_start and due(game, "last_box_try", interval):
        if not game.get("posted"):
            log.warning("No pre-game line was tweeted for %s; skipping.", game["event_id"])
            note_skipped(game, "post-game", "no pre-game line was tweeted to grade against")
            game["done"] = True
            return
        season = season_label(tip)
        rec = record_for(state, season)

        # Grade once. The result and the record bump are stored together, so if
        # the tweet below fails we retry only the tweet, never the count.
        if not game.get("result"):
            try:
                final, stats = check_final_stats(game, tip)
            except Exception as e:
                stats_failed(game, e, interval)
                return
            stats_ok(game)
            if not final:
                return
            if stats is None:
                result = "VOID"
            else:
                pra = stats["pts"] + stats["reb"] + stats["ast"]
                line = game["posted"]["line"]
                result = "OVER" if pra > line else "UNDER" if pra < line else "PUSH"
            rec[result.lower()] += 1
            game["result"] = result
            game["stats"] = stats
            save_state(state)

        if game["result"] == "VOID":
            text = (f"Jokić did not play, so tonight's PRA line ({game['posted']['line']}) is void.\n\n"
                    f"{season} season: {record_line(rec)}\n{HASHTAGS}")
        else:
            text = post_game_text(game, game["stats"], game["result"], rec, season)
        if tweet(text):
            game["result_posted_at"] = now_utc().isoformat()
            game["done"] = True


def main():
    if not ODDS_API_KEY:
        raise SystemExit("Set ODDS_API_KEY")
    if not HIGHLIGHTLY_API_KEY:
        raise SystemExit("Set HIGHLIGHTLY_API_KEY")
    log.info("Starting. DRY_RUN=%s, phone alerts %s", DRY_RUN, "on" if NTFY_TOPIC else "off")
    state = load_state()
    log_known_games(state)
    trim_events()
    while True:
        # Failures are logged as one line each and retried on the next tick.
        try:
            refresh_schedule(state)
        except Exception as e:
            log.warning("Schedule refresh failed: %s; will retry", short_err(e))
            note_error("Odds API (schedule)", e)
        try:
            daily_check(state)
        except Exception as e:
            log.warning("Daily schedule check failed: %s; will retry", short_err(e))
            note_error("Daily schedule check", e)
        # Each game gets its own try so one bad request can't stall the others.
        for game in state["games"].values():
            if game["done"]:
                continue
            try:
                process_game(state, game)
            except Exception as e:
                name = game.get("matchup", game["event_id"])
                log.warning("Processing %s failed: %s; will retry", name, short_err(e))
                note_error(f"Processing {name}", e)
        try:
            save_state(state)
        except Exception as e:
            log.warning("Saving state failed: %s; will retry", short_err(e))
            note_error("Saving state", e)
        time.sleep(TICK_SECONDS)


if __name__ == "__main__":
    main()
