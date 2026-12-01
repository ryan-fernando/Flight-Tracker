#!/usr/bin/env python3
"""
Flight price tracker.

Checks Google Flights (which lists each airline's own fares) for the routes in
config.toml, logs every result to data/prices.csv, and emails price-drop alerts
and a summary.

Usage:
    python tracker.py            # scheduled mode: only runs in the morning/evening window, once per slot
    python tracker.py --force    # run right now regardless of time (manual runs / testing)
    python tracker.py --dry-run  # run checks but don't write files or send email
"""

from __future__ import annotations

import argparse
import csv
import html
import os
import random
import smtplib
import sys
import time
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
PRICES_CSV = DATA_DIR / "prices.csv"
RUNS_CSV = DATA_DIR / "runs.csv"
LATEST_MD = DATA_DIR / "latest.md"

WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}

PRICE_FIELDS = [
    "checked_at", "slot", "route_id", "origin", "destination",
    "depart_date", "return_date", "airline", "price", "currency",
    "stops", "depart_time", "arrive_time", "cheapest_for_dates", "google_flights_url",
]
RUN_FIELDS = ["slot_key", "checked_at", "searches", "searches_ok", "options_logged"]


# ───────────────────────────── data types ─────────────────────────────

@dataclass
class Search:
    route_id: str
    route_name: str
    origin: str
    destination: str
    trip: str                      # "one-way" | "round-trip"
    depart: date
    ret: date | None = None
    target_price: float | None = None

    @property
    def key(self) -> tuple:
        return (self.route_id, self.origin, self.destination,
                self.depart.isoformat(), self.ret.isoformat() if self.ret else "")


@dataclass
class Option:
    airline: str
    price: int
    stops: int
    depart_time: str
    arrive_time: str


@dataclass
class Result:
    search: Search
    ok: bool
    url: str = ""
    options: list[Option] = field(default_factory=list)
    error: str = ""

    @property
    def cheapest(self) -> Option | None:
        return min(self.options, key=lambda o: o.price) if self.options else None


# ───────────────────────────── config / timing ─────────────────────────────

def load_config(path: Path = ROOT / "config.toml") -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def current_slot(now: datetime, cfg: dict, force: bool) -> str | None:
    """Return "morning"/"evening" if we're inside a run window, else None.

    GitHub's cron runs in UTC and can start late, so the workflow fires at both
    the standard-time and daylight-time equivalents; this window check plus the
    once-per-slot log means exactly one real run per slot all year.
    """
    if force:
        return "manual"
    for name, hour in (("morning", cfg["morning_hour"]), ("evening", cfg["evening_hour"])):
        if hour <= now.hour < hour + 2:
            return name
    return None


def slot_already_done(slot_key: str) -> bool:
    if not RUNS_CSV.exists():
        return False
    with open(RUNS_CSV, newline="") as f:
        return any(row["slot_key"] == slot_key for row in csv.DictReader(f))


def build_searches(route: dict, today: date) -> list[Search]:
    window = int(route.get("window_days", 7))
    start = int(route.get("window_start_days", 1))
    days = [today + timedelta(days=d) for d in range(start, window + 1)]
    target = route.get("target_price")
    searches: list[Search] = []

    if route["trip"] == "round-trip":
        dep_wd = WEEKDAYS[route["depart_weekday"]]
        if route.get("target_depart_date"):
            departs = [date.fromisoformat(route["target_depart_date"])]
        else:
            departs = [d for d in days if d.weekday() == dep_wd]
        for dep in departs:
            for rwd_name in route["return_weekdays"]:
                offset = (WEEKDAYS[rwd_name] - dep.weekday()) % 7 or 7
                for dest in route["destinations"]:
                    searches.append(Search(route["id"], route["name"], route["origin"], dest,
                                           "round-trip", dep, dep + timedelta(days=offset), target))
    else:
        for dep in days:
            for dest in route["destinations"]:
                searches.append(Search(route["id"], route["name"], route["origin"], dest,
                                       "one-way", dep, None, target))
    return searches


# ───────────────────────────── fetching ─────────────────────────────

def _fmt_time(sdt) -> str:
    h, m = sdt.time
    return f"{h:02d}:{m:02d}"


def fetch_google_flights(search: Search, cfg: dict) -> Result:
    """Query Google Flights for one search. Retries a few times on network errors."""
    from fast_flights import FlightQuery, FlightsNotFound, Passengers, create_query, get_flights

    legs = [FlightQuery(date=search.depart.isoformat(),
                        from_airport=search.origin, to_airport=search.destination)]
    if search.ret:
        legs.append(FlightQuery(date=search.ret.isoformat(),
                                from_airport=search.destination, to_airport=search.origin))
    query = create_query(
        flights=legs,
        trip=search.trip,
        seat=cfg.get("seat", "economy"),
        passengers=Passengers(adults=int(cfg.get("adults", 1))),
        currency=cfg.get("currency", "CAD"),
        language="en-US",
    )
    url = query.url()

    last_err = ""
    for attempt in range(3):
        try:
            flights = get_flights(query)
            options = []
            for fl in flights:
                if not fl.price or not fl.flights:
                    continue
                first, last = fl.flights[0], fl.flights[-1]
                day_diff = (date(*last.arrival.date) - date(*first.departure.date)).days
                arrive = _fmt_time(last.arrival) + (f" (+{day_diff})" if day_diff > 0 else "")
                options.append(Option(
                    airline=" + ".join(fl.airlines) if fl.airlines else fl.type,
                    price=int(fl.price),
                    stops=len(fl.flights) - 1,
                    depart_time=_fmt_time(first.departure),
                    arrive_time=arrive,
                ))
            return Result(search, ok=True, url=url, options=options)
        except FlightsNotFound:
            return Result(search, ok=True, url=url, options=[])
        except Exception as e:  # network hiccup, Google change, etc.
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(5 * (attempt + 1))
    return Result(search, ok=False, url=url, error=last_err)


# ───────────────────────────── history / alerts ─────────────────────────────

def load_history() -> list[dict]:
    if not PRICES_CSV.exists():
        return []
    with open(PRICES_CSV, newline="") as f:
        return list(csv.DictReader(f))


def previous_lows(history: list[dict]) -> dict[tuple, int]:
    """Lowest price ever logged for each exact itinerary (route, airports, dates)."""
    lows: dict[tuple, int] = {}
    for row in history:
        k = (row["route_id"], row["origin"], row["destination"], row["depart_date"], row["return_date"])
        p = int(float(row["price"]))
        if k not in lows or p < lows[k]:
            lows[k] = p
    return lows


def find_alerts(results: list[Result], lows: dict[tuple, int], min_drop: float) -> list[dict]:
    alerts = []
    for r in results:
        c = r.cheapest
        if not c:
            continue
        prev = lows.get(r.search.key)
        reasons = []
        if prev is not None and c.price <= prev - min_drop:
            reasons.append(f"down ${prev - c.price:,} from previous low of ${prev:,}")
        if r.search.target_price and c.price <= r.search.target_price:
            reasons.append(f"at or below your target of ${r.search.target_price:,.0f}")
        if reasons:
            alerts.append({"result": r, "option": c, "reasons": reasons})
    return alerts


def append_history(results: list[Result], checked_at: str, slot: str, currency: str) -> int:
    DATA_DIR.mkdir(exist_ok=True)
    new_file = not PRICES_CSV.exists()
    n = 0
    with open(PRICES_CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=PRICE_FIELDS)
        if new_file:
            w.writeheader()
        for r in results:
            if not r.options:
                continue
            # one row per airline (its cheapest option) so you can compare carriers over time
            best_by_airline: dict[str, Option] = {}
            for o in r.options:
                if o.airline not in best_by_airline or o.price < best_by_airline[o.airline].price:
                    best_by_airline[o.airline] = o
            cheapest = r.cheapest
            for o in sorted(best_by_airline.values(), key=lambda o: o.price):
                w.writerow({
                    "checked_at": checked_at, "slot": slot,
                    "route_id": r.search.route_id, "origin": r.search.origin,
                    "destination": r.search.destination,
                    "depart_date": r.search.depart.isoformat(),
                    "return_date": r.search.ret.isoformat() if r.search.ret else "",
                    "airline": o.airline, "price": o.price, "currency": currency,
                    "stops": o.stops, "depart_time": o.depart_time, "arrive_time": o.arrive_time,
                    "cheapest_for_dates": "yes" if o is cheapest else "",
                    "google_flights_url": r.url,
                })
                n += 1
    return n


def record_run(slot_key: str, checked_at: str, results: list[Result], logged: int) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    new_file = not RUNS_CSV.exists()
    with open(RUNS_CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=RUN_FIELDS)
        if new_file:
            w.writeheader()
        w.writerow({"slot_key": slot_key, "checked_at": checked_at, "searches": len(results),
                    "searches_ok": sum(r.ok for r in results), "options_logged": logged})


# ───────────────────────────── reporting ─────────────────────────────

def _dates_label(s: Search) -> str:
    d = s.depart.strftime("%a %b %-d")
    return f"{d} → {s.ret.strftime('%a %b %-d')}" if s.ret else d


def _stops_label(n: int) -> str:
    return "nonstop" if n == 0 else f"{n} stop" + ("s" if n > 1 else "")


def render_markdown(results: list[Result], alerts: list[dict], checked_at: str, currency: str) -> str:
    lines = [f"# Flight prices — checked {checked_at}", ""]
    if alerts:
        lines += ["## 🔻 Price alerts", ""]
        for a in alerts:
            s, o = a["result"].search, a["option"]
            lines.append(f"- **{s.origin}→{s.destination} {_dates_label(s)}**: "
                         f"${o.price:,} {currency} on {o.airline} — {'; '.join(a['reasons'])}")
        lines.append("")
    by_route: dict[str, list[Result]] = {}
    for r in results:
        by_route.setdefault(r.search.route_name, []).append(r)
    for name, rs in by_route.items():
        lines += [f"## {name}", "", "| Dates | To | Cheapest | Airline | Stops | Times |",
                  "|---|---|---:|---|---|---|"]
        for r in rs:
            c = r.cheapest
            if c:
                lines.append(f"| {_dates_label(r.search)} | {r.search.destination} | "
                             f"[${c.price:,}]({r.url}) | {c.airline} | {_stops_label(c.stops)} | "
                             f"{c.depart_time}–{c.arrive_time} |")
            else:
                note = "no flights found" if r.ok else "check failed"
                lines.append(f"| {_dates_label(r.search)} | {r.search.destination} | — | {note} | | |")
        lines.append("")
    return "\n".join(lines)


def render_html(results: list[Result], alerts: list[dict], checked_at: str, currency: str) -> str:
    e = html.escape
    out = [f"<div style='font-family:-apple-system,Segoe UI,Arial,sans-serif;font-size:14px;color:#222'>",
           f"<h2 style='margin:0 0 4px'>Flight prices</h2>",
           f"<div style='color:#666;margin-bottom:16px'>Checked {e(checked_at)} · prices in {e(currency)}, per person</div>"]
    if alerts:
        out.append("<div style='background:#eaf7ee;border-left:4px solid #1f9d55;padding:10px 14px;margin-bottom:18px'>"
                   "<b>Price alerts</b><ul style='margin:6px 0 0;padding-left:18px'>")
        for a in alerts:
            s, o, r = a["result"].search, a["option"], a["result"]
            out.append(f"<li><b>{e(s.origin)}→{e(s.destination)} {e(_dates_label(s))}</b>: "
                       f"<a href='{e(r.url)}'>${o.price:,}</a> on {e(o.airline)} — {e('; '.join(a['reasons']))}</li>")
        out.append("</ul></div>")
    by_route: dict[str, list[Result]] = {}
    for r in results:
        by_route.setdefault(r.search.route_name, []).append(r)
    th = "style='text-align:left;padding:6px 10px;border-bottom:2px solid #ddd'"
    td = "style='padding:6px 10px;border-bottom:1px solid #eee'"
    for name, rs in by_route.items():
        out.append(f"<h3 style='margin:18px 0 6px'>{e(name)}</h3><table style='border-collapse:collapse'>"
                   f"<tr><th {th}>Dates</th><th {th}>To</th><th {th}>Cheapest</th><th {th}>Airline</th>"
                   f"<th {th}>Stops</th><th {th}>Times</th></tr>")
        for r in rs:
            c = r.cheapest
            if c:
                out.append(f"<tr><td {td}>{e(_dates_label(r.search))}</td><td {td}>{e(r.search.destination)}</td>"
                           f"<td {td}><a href='{e(r.url)}'><b>${c.price:,}</b></a></td><td {td}>{e(c.airline)}</td>"
                           f"<td {td}>{_stops_label(c.stops)}</td><td {td}>{e(c.depart_time)}–{e(c.arrive_time)}</td></tr>")
            else:
                note = "no flights found" if r.ok else "check failed"
                out.append(f"<tr><td {td}>{e(_dates_label(r.search))}</td><td {td}>{e(r.search.destination)}</td>"
                           f"<td {td} colspan='4' style='color:#999'>{note}</td></tr>")
        out.append("</table>")
    out.append("<p style='color:#888;font-size:12px;margin-top:20px'>Prices from Google Flights. "
               "Click a price to open that search and book with the airline.</p></div>")
    return "".join(out)


def send_email(subject: str, text: str, html_body: str) -> bool:
    host, user, pwd, to = (os.environ.get(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "EMAIL_TO"))
    if not all((host, user, pwd, to)):
        print("Email not configured (SMTP_HOST/SMTP_USER/SMTP_PASSWORD/EMAIL_TO) — skipping:", subject)
        return False
    port = int(os.environ.get("SMTP_PORT", "587"))
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, os.environ.get("EMAIL_FROM", user), to
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30) as s:
            s.login(user, pwd); s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(); s.login(user, pwd); s.send_message(msg)
    print("Sent email:", subject)
    return True


# ───────────────────────────── main ─────────────────────────────

def run(force: bool = False, dry_run: bool = False, fetcher=fetch_google_flights,
        now: datetime | None = None) -> int:
    cfg = load_config()
    tz = ZoneInfo(cfg.get("timezone", "America/Vancouver"))
    now = now or datetime.now(tz)
    slot = current_slot(now, cfg, force)
    if slot is None:
        print(f"{now:%Y-%m-%d %H:%M %Z}: outside the morning/evening window — nothing to do.")
        return 0
    slot_key = f"{now.date().isoformat()}-{slot}"
    if slot != "manual" and slot_already_done(slot_key):
        print(f"{slot_key} already done — skipping duplicate trigger.")
        return 0

    checked_at = now.strftime("%Y-%m-%d %H:%M")
    currency = cfg.get("currency", "CAD")
    searches = [s for route in cfg["routes"] for s in build_searches(route, now.date())]
    print(f"Running {len(searches)} searches ({slot}, {checked_at}).")

    results: list[Result] = []
    for i, s in enumerate(searches):
        if i:
            time.sleep(cfg.get("request_delay", 3) + random.uniform(0, 1.5))
        r = fetcher(s, cfg)
        c = r.cheapest
        status = (f"${c.price:,} {c.airline}" if c else "no flights") if r.ok else f"FAILED ({r.error})"
        print(f"  {s.origin}→{s.destination} {_dates_label(s)}: {status}")
        results.append(r)

    ok = [r for r in results if r.ok]
    alerts = find_alerts(ok, previous_lows(load_history()), float(cfg.get("min_drop", 10)))
    md = render_markdown(results, alerts, checked_at, currency)
    page = render_html(results, alerts, checked_at, currency)

    if dry_run:
        print(md)
        return 0 if ok else 1

    logged = append_history(ok, checked_at, slot, currency)
    record_run(slot_key, checked_at, results, logged)
    LATEST_MD.write_text(md)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(md)

    if not ok:
        send_email("⚠️ Flight tracker: every search failed",
                   "All searches failed this run. Errors:\n" + "\n".join(r.error for r in results),
                   "<p>All searches failed this run.</p><pre>" +
                   html.escape("\n".join(r.error for r in results)) + "</pre>")
        return 1

    if alerts:
        best = min(alerts, key=lambda a: a["option"].price)
        s = best["result"].search
        send_email(f"🔻 Price drop: {s.origin}→{s.destination} ${best['option'].price:,} "
                   f"({_dates_label(s)})" + (f" +{len(alerts) - 1} more" if len(alerts) > 1 else ""),
                   md, page)  # the alert email includes the full summary, so no second email
    elif cfg.get("summary_runs", "every") == "every" or slot in ("evening", "manual"):
        send_email(f"✈️ Flight prices — {now:%a %b %-d} {slot}", md, page)

    print(f"Logged {logged} rows; {len(alerts)} alert(s).")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true", help="run now regardless of time window")
    ap.add_argument("--dry-run", action="store_true", help="don't write files or send email")
    args = ap.parse_args()
    sys.exit(run(force=args.force, dry_run=args.dry_run))
