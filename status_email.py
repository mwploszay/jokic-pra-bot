#!/usr/bin/env python3
"""
Daily status email for the Jokic PRA bot.

Runs on its own (a systemd timer, see deploy/jokic-pra-status.timer), separate from
the bot, so the email still goes out if the bot has crashed. It reads systemd, the
journal, state.json and events.jsonl, and sends one plain-text email through ntfy's
email forwarding over HTTPS (DigitalOcean blocks outgoing SMTP ports on droplets).

Environment variables (on the server they come from /etc/jokic-pra-bot.env)
  STATUS_EMAIL_TO            Recipient address (on ntfy.sh it must be verified in the ntfy account)
  STATUS_NTFY_TOPIC          ntfy topic used to send the email (its own topic, so the daily
                             report doesn't ping the phone like NTFY_TOPIC alerts do)
  STATUS_NTFY_TOKEN          ntfy access token (tk_...); ntfy.sh only forwards email for accounts
  HIGHLIGHTLY_API_KEY        Used to look up the next game (the Odds API list is incomplete)

Usage
  python status_email.py            build and send the email
  python status_email.py --print    build it and print it, send nothing
"""
import json
import os
import subprocess
import sys
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import jokic_pra_bot as bot

SERVICE = "jokic-pra-bot"
ET = ZoneInfo("America/New_York")
WINDOW = timedelta(hours=24)
NEXT_GAME_LOOKAHEAD_DAYS = 4     # Highlightly requests (1 per day looked at; 100/day shared with the bot)
SEND_ATTEMPTS = 3


def et(dt, fmt="%a %b %d, %I:%M %p ET"):
    return dt.astimezone(ET).strftime(fmt).replace(" 0", " ")


def human_duration(td):
    mins = int(td.total_seconds() // 60)
    d, rem = divmod(mins, 24 * 60)
    h, m = divmod(rem, 60)
    return f"{d}d {h}h {m}m" if d else f"{h}h {m}m"


class Report:
    def __init__(self):
        self.now = bot.now_utc()
        self.since = self.now - WINDOW
        self.lines = []
        self.errors = []     # (source, detail, ts or None)
        self.skipped = []    # one-line strings
        self.state = None
        self.events = []

    def add(self, key, value):
        self.lines.append(f"{key}: {value}")

    def section(self, key, fn):
        """Run one section; a failure becomes an error line instead of stopping the email."""
        try:
            fn()
        except Exception as e:
            self.add(key, f"unknown ({bot.short_err(e)})")
            self.errors.append((f"Status email ({key})", bot.short_err(e), None))

    # ---------------------------------------------------------- service ---
    def service(self):
        out = subprocess.run(
            ["systemctl", "show", SERVICE, "--timestamp=unix", "-p", "ActiveState", "-p", "SubState",
             "-p", "ActiveEnterTimestamp", "-p", "InactiveEnterTimestamp", "-p", "NRestarts"],
            capture_output=True, text=True, timeout=30, check=True).stdout
        p = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)

        def ts(key):
            v = p.get(key, "").lstrip("@")
            return datetime.fromtimestamp(int(v), timezone.utc) if v.isdigit() and int(v) else None

        status = f"{p.get('ActiveState', '?')}/{p.get('SubState', '?')}"
        if p.get("ActiveState") == "active" and p.get("SubState") == "running":
            up = ts("ActiveEnterTimestamp")
            self.add("Service", f"running (systemd: {status})")
            self.add("Uptime", f"{human_duration(self.now - up)} (since {et(up)})" if up else "unknown")
        else:
            down = ts("InactiveEnterTimestamp")
            self.add("Service", f"stopped (systemd: {status})")
            self.add("Uptime", f"0 (down since {et(down)})" if down else "0")
            self.errors.append(("Service", f"{SERVICE} is not running (systemd: {status})", None))

        # Crashes in the window. systemd logs "Failed with result" when the bot exits on
        # its own with an error (a normal stop or restart doesn't log that).
        out = subprocess.run(
            ["journalctl", "-u", SERVICE, "--since", f"@{int(self.since.timestamp())}",
             "--no-pager", "-o", "short-unix", "-g", "Main process exited|Failed with result"],
            capture_output=True, text=True, timeout=60)
        if out.returncode not in (0, 1):   # 1 = no matches
            raise RuntimeError(f"journalctl failed: {out.stderr.strip()[:150]}")
        last_exit = None
        for line in out.stdout.splitlines():
            stamp, _, msg = line.partition(" ")
            if "Main process exited" in msg:
                last_exit = msg.split("Main process exited", 1)[1].strip(" ,.")
            elif "Failed with result" in msg:
                when = datetime.fromtimestamp(float(stamp), timezone.utc)
                self.errors.append(("Service crashed", last_exit or msg.split(": ", 1)[-1], when))

    # ------------------------------------------------------------ data ---
    def load(self):
        self.state = bot.load_state()
        if bot.EVENTS_PATH.exists():
            for line in bot.EVENTS_PATH.read_text(encoding="utf-8").splitlines():
                try:
                    ev = json.loads(line)
                    ev["ts"] = bot.parse_ts(ev["ts"])
                except Exception:
                    continue
                if ev["ts"] >= self.since:
                    self.events.append(ev)
        for ev in self.events:
            if ev["kind"] == "error":
                self.errors.append((ev.get("source", "?"), ev.get("detail", "?"), ev["ts"]))
            elif ev["kind"] == "skipped":
                self.skipped.append(f"{ev.get('tweet', '?')} tweet for {ev.get('matchup', '?')}: "
                                    f"{ev.get('reason', '?')}")

    def posts(self):
        """Every successful tweet as (time, kind, matchup), from state.json.

        Older games have no *_posted_at; for them the last attempt time is the
        successful one (the bot stops trying once a tweet goes out).
        """
        out = []
        for g in self.state["games"].values():
            at = g.get("pre_posted_at") or (g.get("last_pre_try") if g.get("pre_posted") else None)
            if at:
                out.append((bot.parse_ts(at), "pre-game", g["matchup"]))
            at = g.get("result_posted_at") or (g.get("last_box_try") if g.get("done") and g.get("result") else None)
            if at:
                out.append((bot.parse_ts(at), "post-game", g["matchup"]))
        return sorted(out)

    def activity(self):
        games = sorted((g for g in self.state["games"].values()
                        if self.since <= bot.parse_ts(g["tip"]) <= self.now), key=lambda g: g["tip"])
        desc = "; ".join(f"{g['matchup']} ({et(bot.parse_ts(g['tip']), '%b %d %I:%M %p ET')}, "
                         f"{g.get('result') or 'not graded yet'})" for g in games)
        self.add("Games tracked (last 24h)", f"{len(games)}" + (f" - {desc}" if desc else ""))

        posts = self.posts()
        recent = [p for p in posts if p[0] >= self.since]
        pre = sum(1 for p in recent if p[1] == "pre-game")
        self.add("Tweets posted (last 24h)", f"{len(recent)} (pre-game {pre} / post-game {len(recent) - pre})")
        self.add("Tweets skipped (last 24h)", f"{len(self.skipped)}" if self.skipped else "none")
        for s in self.skipped:
            self.add("  Skipped", s)

        if posts:
            ts, kind, matchup = posts[-1]
            self.add("Last successful post", f"{et(ts)} ({kind}, {matchup})")
        else:
            self.add("Last successful post", "none recorded")

    def record(self):
        season = bot.season_label(self.now)
        rec = self.state["records"].get(season)
        if not rec:
            self.add(f"Season record vs closing line ({season})", "no games graded yet")
            return
        s = f"{rec['over']} overs / {rec['under']} unders"
        if rec.get("push"):
            s += f" / {rec['push']} pushes"
        if rec.get("void"):
            s += f" / {rec['void']} void"
        graded = rec["over"] + rec["under"]
        if graded:
            s += f" ({rec['over'] / graded:.0%} overs)"
        self.add(f"Season record vs closing line ({season})", s)

    # -------------------------------------------------------- next game ---
    def next_game(self):
        """Earliest upcoming game. The Odds API lists games only 1-2 days ahead (and a few
        marquee games much earlier), so also ask Highlightly about the next few days."""
        candidates = [(bot.parse_ts(g["tip"]), g["matchup"]) for g in self.state["games"].values()
                      if not g["done"] and bot.parse_ts(g["tip"]) > self.now]
        lookup_err = None
        if bot.HIGHLIGHTLY_API_KEY:
            day0 = self.now - bot.HL_DATE_OFFSET
            for i in range(NEXT_GAME_LOOKAHEAD_DAYS):
                try:
                    data, _ = bot.hl_get("/matches", {"league": "NBA", "timezone": "America/Denver",
                                                      "date": (day0 + timedelta(days=i)).strftime("%Y-%m-%d")})
                except Exception as e:
                    lookup_err = bot.short_err(e)
                    break
                found = False
                for m in data.get("data") or []:
                    home = (m.get("homeTeam") or {}).get("name", "")
                    away = (m.get("awayTeam") or {}).get("name", "")
                    if "Nuggets" not in home + away:
                        continue
                    tip = bot.parse_ts(m["date"])
                    if tip > self.now:
                        found = True
                        candidates.append((tip, f"Nuggets vs {away}" if "Nuggets" in home else f"Nuggets @ {home}"))
                if found:
                    break
        if lookup_err:
            self.errors.append(("Highlightly (next-game lookup)", lookup_err, None))
        if candidates:
            tip, matchup = min(candidates)
            self.add("Next game", f"{et(tip)} - {matchup}")
        else:
            self.add("Next game", "no game scheduled"
                     + (f" in the next {NEXT_GAME_LOOKAHEAD_DAYS} days" if bot.HIGHLIGHTLY_API_KEY and not lookup_err else ""))

    # ----------------------------------------------------------- errors ---
    def error_lines(self):
        groups = OrderedDict()
        for source, detail, ts in self.errors:
            g = groups.setdefault((source, detail), [0, None])
            g[0] += 1
            if ts and (g[1] is None or ts > g[1]):
                g[1] = ts
        total = len(self.errors)
        lines = [f"Errors last 24h: {total}" if total else "Errors last 24h: none"]
        for (source, detail), (n, last) in groups.items():
            extra = []
            if n > 1:
                extra.append(f"{n}x")
            if last:
                extra.append(f"last {et(last, '%I:%M %p ET').lstrip('0')}")
            lines.append(f"  Error: {source} - {detail}" + (f" ({', '.join(extra)})" if extra else ""))
        return lines

    def build(self):
        self.section("Service", self.service)
        try:
            self.load()
        except Exception as e:
            self.errors.append(("Reading state.json / events.jsonl", bot.short_err(e), None))
        if self.state is not None:
            self.section("Activity", self.activity)
            self.section("Season record", self.record)
            self.section("Next game", self.next_game)
        else:
            self.add("Activity", "unknown (could not read state.json)")
        # Errors go after the activity lines, before the record, as the request lists them.
        body = self.lines[:]
        cut = next((i for i, l in enumerate(body) if l.startswith("Last successful post")), len(body))
        body[cut:cut] = self.error_lines()
        body.append(f"Report time: {et(self.now)}")
        attention = bool(self.errors or self.skipped)
        subject = f"[Status] Jokic PRA bot - {'ATTENTION' if attention else 'OK'}"
        return subject, "\n".join(body) + "\n"


def send(subject, body):
    """Publish to the status topic with an Email header; ntfy emails it to the recipient."""
    headers = {
        "Title": subject,          # becomes the email subject
        "Email": os.environ["STATUS_EMAIL_TO"].strip(),
        "Priority": "low",
    }
    token = os.environ.get("STATUS_NTFY_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{bot.NTFY_BASE}/{os.environ['STATUS_NTFY_TOPIC'].strip()}"
    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            r = bot.requests.post(url, data=body.encode("utf-8"), headers=headers, timeout=30)
            if r.status_code >= 400:
                err = f"HTTP {r.status_code}: {r.text.strip()[:200]}"
                # 4xx (other than rate limiting) means bad setup; retrying won't help.
                if r.status_code < 500 and r.status_code != 429:
                    raise RuntimeError(err)
                raise ConnectionError(err)
            return
        except RuntimeError:
            raise
        except Exception as e:
            if attempt == SEND_ATTEMPTS:
                raise
            print(f"Send attempt {attempt} failed: {bot.short_err(e)}; retrying in 60s", file=sys.stderr)
            time.sleep(60)


def main():
    subject, body = Report().build()
    print(subject)
    print(body)
    if "--print" in sys.argv:
        return
    try:
        send(subject, body)
    except Exception as e:
        # Fall back to a phone alert so a broken email setup doesn't go unnoticed.
        bot.alert(f"Daily status email failed to send ({bot.short_err(e)}). Status: {subject}")
        raise SystemExit(f"Sending failed: {bot.short_err(e)}")
    print("Sent.")


if __name__ == "__main__":
    main()
