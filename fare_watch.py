#!/usr/bin/env python3
"""fare-watch: weekly WhatsApp alerts for cheap weekend flights from NYC.

Usage:
  python fare_watch.py            # search, then send the WhatsApp digest
  python fare_watch.py --dry-run  # search and print the digest, don't send
  python fare_watch.py --plan     # list the trips that would be searched (uses no API calls)

Environment variables:
  SERPAPI_KEY        SerpApi key (needed unless --plan)
  CALLMEBOT_PHONE    your WhatsApp number, e.g. +15551234567 (needed to send)
  CALLMEBOT_APIKEY   your CallMeBot API key (needed to send)
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import requests
import yaml

SERPAPI_URL = "https://serpapi.com/search.json"
CALLMEBOT_URL = "https://api.callmebot.com/whatsapp.php"
THURSDAY = 3  # date.weekday()
AIRLINE_NAMES = {"DL": "Delta", "WN": "Southwest", "UA": "United", "B6": "JetBlue"}
MAX_LINES_IN_MESSAGE = 12
LOG_FIELDS = [
    "checked_on", "destination", "pattern", "depart", "return", "days_out",
    "price", "stops", "total_minutes", "airlines", "origin",
    "google_price_level", "google_typical_low", "google_typical_high", "note",
]


@dataclass(frozen=True)
class Trip:
    dest: str
    depart: dt.date
    ret: dt.date
    pattern: str


@dataclass(frozen=True)
class Fare:
    price: int
    stops: int
    minutes: int
    airlines: tuple[str, ...]
    origin: str
    depart_time: str


# ---------- planning ----------

def load_config(path: str | Path) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def window_for(month: int, cfg: dict) -> tuple[int, int]:
    windows = cfg["search_window_weeks"]
    lo, hi = windows["fall"] if month in cfg["fall_months"] else windows["default"]
    return lo, hi


def trips_to_search(cfg: dict, today: dt.date) -> list[Trip]:
    """Thursdays N weeks out, where N falls in the search window for that trip's season."""
    windows = cfg["search_window_weeks"].values()
    lo = min(w[0] for w in windows)
    hi = max(w[1] for w in windows)
    base_thursday = today + dt.timedelta(days=(THURSDAY - today.weekday()) % 7)

    departs = []
    for weeks in range(lo, hi + 1):
        depart = base_thursday + dt.timedelta(weeks=weeks)
        w_lo, w_hi = window_for(depart.month, cfg)
        if w_lo <= weeks <= w_hi:
            departs.append(depart)
    # Where summer's window meets fall's, up to 5 weekends qualify; drop the closest to stay on budget.
    departs = departs[-cfg["max_weekends_per_run"]:]

    trips = []
    for depart in departs:
        for pattern, offset in cfg["date_patterns"].items():
            ret = depart + dt.timedelta(days=offset)
            for dest in cfg["destinations"]:
                trips.append(Trip(dest, depart, ret, pattern))
    return trips


# ---------- searching ----------

def search(trip: Trip, cfg: dict, api_key: str) -> dict:
    params = {
        "engine": "google_flights",
        "type": "1",  # round trip
        "departure_id": ",".join(cfg["origins"]),
        "arrival_id": trip.dest,
        "outbound_date": trip.depart.isoformat(),
        "return_date": trip.ret.isoformat(),
        "include_airlines": ",".join(cfg["airlines"]),
        "stops": "2",  # 1 stop or fewer
        "max_duration": str(cfg["max_one_stop_minutes"]),
        "currency": cfg.get("currency", "USD"),
        "hl": "en",
        "gl": "us",
        "api_key": api_key,
    }
    resp = requests.get(SERPAPI_URL, params=params, timeout=60)
    data = resp.json()
    error = data.get("error")
    if error:
        if "hasn't returned any results" in error:
            return {}
        raise RuntimeError(error)
    resp.raise_for_status()
    return data


def airline_code(leg: dict) -> str:
    number = leg.get("flight_number") or ""
    return number.split()[0] if number.strip() else leg.get("airline", "?")


def parse_fares(data: dict) -> list[Fare]:
    fares = []
    for option in data.get("best_flights", []) + data.get("other_flights", []):
        legs = option.get("flights") or []
        price = option.get("price")
        if not legs or price is None:
            continue
        fares.append(Fare(
            price=int(price),
            stops=len(legs) - 1,
            minutes=int(option.get("total_duration") or sum(l.get("duration", 0) for l in legs)),
            airlines=tuple(sorted({airline_code(l) for l in legs})),
            origin=legs[0]["departure_airport"]["id"],
            depart_time=legs[0]["departure_airport"].get("time", "")[-5:],
        ))
    return fares


def choose_fare(fares: list[Fare], cfg: dict) -> Fare | None:
    """Nonstop preferred; a 1-stop wins only if it saves more than one_stop_min_savings.
    If there is no nonstop on the allowed airlines, the best 1-stop is used."""
    allowed = set(cfg["airlines"])
    ok = [f for f in fares if set(f.airlines) <= allowed]
    nonstop = min((f for f in ok if f.stops == 0), key=lambda f: f.price, default=None)
    one_stop = min(
        (f for f in ok if f.stops == 1 and f.minutes <= cfg["max_one_stop_minutes"]),
        key=lambda f: f.price,
        default=None,
    )
    if nonstop and one_stop and nonstop.price - one_stop.price > cfg["one_stop_min_savings"]:
        return one_stop
    return nonstop or one_stop


# ---------- fare log ----------

def log_row(trip: Trip, today: dt.date, fare: Fare | None, insights: dict, note: str = "") -> dict:
    typical = insights.get("typical_price_range") or ["", ""]
    return {
        "checked_on": today.isoformat(),
        "destination": trip.dest,
        "pattern": trip.pattern,
        "depart": trip.depart.isoformat(),
        "return": trip.ret.isoformat(),
        "days_out": (trip.depart - today).days,
        "price": fare.price if fare else "",
        "stops": fare.stops if fare else "",
        "total_minutes": fare.minutes if fare else "",
        "airlines": "/".join(fare.airlines) if fare else "",
        "origin": fare.origin if fare else "",
        "google_price_level": insights.get("price_level", ""),
        "google_typical_low": typical[0],
        "google_typical_high": typical[1],
        "note": note,
    }


def append_log(rows: list[dict], path: Path) -> None:
    """Append one row per searched trip. The weekly commit of this file also keeps the
    public repo 'active', so GitHub doesn't pause the schedule after 60 days."""
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists()
    with open(path, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        if is_new:
            writer.writeheader()
        writer.writerows(rows)


# ---------- alerting ----------

def google_flights_link(trip: Trip) -> str:
    q = f"Flights to {trip.dest} from NYC on {trip.depart} through {trip.ret}"
    return "https://www.google.com/travel/flights?q=" + urllib.parse.quote(q)


def short_date(d: dt.date) -> str:
    return f"{d:%a} {d.month}/{d.day}"


def fare_line(trip: Trip, fare: Fare) -> str:
    if fare.stops == 0:
        stops = "nonstop"
    else:
        stops = f"1 stop, {fare.minutes // 60}h{fare.minutes % 60:02d}"
    airline = "/".join(AIRLINE_NAMES.get(a, a) for a in fare.airlines)
    return (f"${fare.price} {fare.origin}→{trip.dest} · {short_date(trip.depart)}–{short_date(trip.ret)}"
            f" · {stops} · {airline}\n{google_flights_link(trip)}")


def build_message(hits: list[tuple[Trip, Fare]], cfg: dict) -> str:
    hits = sorted(hits, key=lambda h: h[1].price)
    shown, extra = hits[:MAX_LINES_IN_MESSAGE], len(hits) - MAX_LINES_IN_MESSAGE
    hot = [h for h in shown if h[1].price < cfg["hot_price"]]
    rest = [h for h in shown if h[1].price >= cfg["hot_price"]]

    lines = [f"✈️ *fare-watch*: {len(hits)} weekend trip(s) under ${cfg['alert_price']}"]
    if hot:
        lines += ["", f"🔥 *Under ${cfg['hot_price']}*"] + [fare_line(t, f) for t, f in hot]
    if rest:
        lines += ["", f"*Under ${cfg['alert_price']}*"] + [fare_line(t, f) for t, f in rest]
    if extra > 0:
        lines += ["", f"+{extra} more in the GitHub Actions log"]
    return "\n".join(lines)


def send_whatsapp(text: str, phone: str, apikey: str) -> None:
    resp = requests.get(CALLMEBOT_URL, params={"phone": phone, "text": text, "apikey": apikey}, timeout=60)
    # Don't log the request URL: it contains the API key.
    reply = " ".join(resp.text.split())[:200]
    if resp.status_code != 200 or "invalid" in reply.lower():
        raise RuntimeError(f"CallMeBot send failed (HTTP {resp.status_code}): {reply}")
    print(f"CallMeBot replied: {reply}")


# ---------- main ----------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="list trips to search; no API calls")
    mode.add_argument("--dry-run", action="store_true", help="search and print, but don't send WhatsApp")
    parser.add_argument("--config", default=Path(__file__).with_name("config.yaml"))
    parser.add_argument("--today", type=dt.date.fromisoformat, default=dt.date.today(),
                        help="pretend today is this date (YYYY-MM-DD)")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    trips = trips_to_search(cfg, args.today)
    cap = cfg["max_searches_per_run"]
    if len(trips) > cap:
        print(f"WARNING: {len(trips)} trips planned; only the first {cap} will be searched.")
        trips = trips[:cap]

    print(f"{len(trips)} searches planned (today = {args.today}):")
    for t in trips:
        print(f"  {t.dest} {t.pattern} {t.depart} → {t.ret}")
    if args.plan:
        return 0

    api_key = os.environ.get("SERPAPI_KEY")
    if not api_key:
        print("ERROR: SERPAPI_KEY is not set.")
        return 1

    hits, failures, rows = [], 0, []
    for trip in trips:
        try:
            data = search(trip, cfg, api_key)
            fare = choose_fare(parse_fares(data), cfg)
        except Exception as e:  # keep going; one bad search shouldn't kill the run
            failures += 1
            print(f"  ✗ {trip.dest} {trip.depart}: {e}")
            rows.append(log_row(trip, args.today, None, {}, note=f"error: {e}"[:200]))
            continue
        rows.append(log_row(trip, args.today, fare, data.get("price_insights") or {},
                            note="" if fare else "no qualifying fare"))
        label = f"${fare.price} ({'nonstop' if fare.stops == 0 else '1 stop'}, {'/'.join(fare.airlines)})" if fare else "no qualifying fare"
        print(f"  {trip.dest} {trip.pattern} {trip.depart}: {label}")
        if fare and fare.price < cfg["alert_price"]:
            hits.append((trip, fare))
        time.sleep(1)

    log_file = cfg.get("log_file", "data/fare_log.csv")
    append_log(rows, Path(__file__).parent / log_file)
    print(f"Logged {len(rows)} rows to {log_file}")

    if failures == len(trips):
        print("ERROR: every search failed.")
        return 1

    if not hits:
        print("No qualifying fares this week; no message sent.")
        return 0

    message = build_message(hits, cfg)
    print("\n--- message ---\n" + message)
    if args.dry_run:
        return 0

    phone, apikey = os.environ.get("CALLMEBOT_PHONE"), os.environ.get("CALLMEBOT_APIKEY")
    if not (phone and apikey):
        print("ERROR: CALLMEBOT_PHONE / CALLMEBOT_APIKEY not set; message not sent.")
        return 1
    send_whatsapp(message, phone, apikey)
    print("WhatsApp message sent.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
