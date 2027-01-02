import datetime as dt
from pathlib import Path

import fare_watch as fw

CFG = fw.load_config(Path(__file__).resolve().parent.parent / "config.yaml")


def fare(price, stops=0, minutes=345, airlines=("UA",)):
    return fw.Fare(price, stops, minutes, airlines, "EWR", "07:39")


# ---- planning ----

def test_winter_run_searches_4_to_7_weeks_out():
    today = dt.date(2026, 12, 3)  # a Thursday
    trips = fw.trips_to_search(CFG, today)
    departs = sorted({t.depart for t in trips})
    assert departs == [today + dt.timedelta(weeks=w) for w in (4, 5, 6, 7)]
    assert all(t.depart.weekday() == fw.THURSDAY for t in trips)
    assert len(trips) == 4 * 2 * 6  # weekends x date patterns x destinations


def test_fall_trips_use_5_to_8_weeks():
    today = dt.date(2026, 8, 20)  # Thursday; 5-8 weeks out lands in Sep/Oct
    departs = sorted({t.depart for t in fw.trips_to_search(CFG, today)})
    assert departs == [today + dt.timedelta(weeks=w) for w in (5, 6, 7, 8)]


def test_summer_to_fall_transition_capped_at_4_weekends():
    today = dt.date(2026, 7, 9)  # weeks 4-7 land in Aug, week 8 in Sep -> 5 qualify
    departs = sorted({t.depart for t in fw.trips_to_search(CFG, today)})
    assert departs == [today + dt.timedelta(weeks=w) for w in (5, 6, 7, 8)]


def test_return_dates_match_patterns():
    trips = fw.trips_to_search(CFG, dt.date(2026, 12, 3))
    gaps = {(t.pattern, (t.ret - t.depart).days) for t in trips}
    assert gaps == {("Thu-Sun", 3), ("Thu-Tue", 5)}
    assert all(t.ret.weekday() in (6, 1) for t in trips)  # Sunday or Tuesday


def test_non_thursday_run_still_targets_thursdays():
    trips = fw.trips_to_search(CFG, dt.date(2026, 12, 1))  # a Tuesday
    assert all(t.depart.weekday() == fw.THURSDAY for t in trips)


def test_weekly_budget_fits_free_plan():
    # ~4.35 Thursdays a month; must stay under SerpApi's 250 free searches.
    per_run = max(len(fw.trips_to_search(CFG, dt.date(2026, 1, 1) + dt.timedelta(weeks=w))) for w in range(53))
    assert per_run <= CFG["max_searches_per_run"]
    assert per_run * 4.35 < 250


# ---- fare selection ----

def test_nonstop_preferred_when_savings_small():
    assert fw.choose_fare([fare(412), fare(377, stops=1, minutes=580)], CFG).price == 412


def test_one_stop_wins_when_saving_over_100():
    assert fw.choose_fare([fare(412), fare(290, stops=1, minutes=500)], CFG).price == 290


def test_exactly_100_saving_keeps_nonstop():
    assert fw.choose_fare([fare(400), fare(300, stops=1, minutes=500)], CFG).price == 400


def test_one_stop_over_10_hours_ignored():
    assert fw.choose_fare([fare(412), fare(200, stops=1, minutes=601)], CFG).price == 412


def test_one_stop_used_when_no_nonstop():
    assert fw.choose_fare([fare(380, stops=1, minutes=520)], CFG).price == 380


def test_disallowed_airlines_filtered():
    assert fw.choose_fare([fare(300, airlines=("AA",)), fare(412)], CFG).price == 412
    assert fw.choose_fare([fare(300, airlines=("AA",))], CFG) is None


# ---- parsing & message ----

SAMPLE = {
    "best_flights": [{
        "flights": [{"departure_airport": {"id": "EWR", "time": "2027-01-14 15:00"},
                     "duration": 335, "flight_number": "UA 1660", "airline": "United"}],
        "total_duration": 335, "price": 412,
    }],
    "other_flights": [{
        "flights": [
            {"departure_airport": {"id": "LGA", "time": "2027-01-14 10:00"}, "duration": 259, "flight_number": "UA 2617"},
            {"departure_airport": {"id": "IAH", "time": "2027-01-14 14:25"}, "duration": 182, "flight_number": "UA 1798"},
        ],
        "total_duration": 507, "price": 382,
    }, {"flights": [], "price": 100}],  # malformed option is skipped
}


def test_parse_fares():
    fares = fw.parse_fares(SAMPLE)
    assert [(f.price, f.stops, f.minutes, f.airlines, f.origin) for f in fares] == [
        (412, 0, 335, ("UA",), "EWR"),
        (382, 1, 507, ("UA",), "LGA"),
    ]


def test_dry_run_writes_log_and_does_not_send(tmp_path, monkeypatch):
    import csv
    import yaml

    log = tmp_path / "fare_log.csv"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump({**CFG, "log_file": str(log)}))

    data = dict(SAMPLE, price_insights={"price_level": "high", "typical_price_range": [180, 335]})
    calls = {"search": 0}

    def fake_search(trip, cfg, key):
        calls["search"] += 1
        if trip.dest == "RNO":
            raise RuntimeError("boom")
        return data

    monkeypatch.setattr(fw, "search", fake_search)
    monkeypatch.setattr(fw.time, "sleep", lambda s: None)
    monkeypatch.setattr(fw, "shorten_link", lambda url: url)
    monkeypatch.setattr(fw, "send_whatsapp", lambda *a: (_ for _ in ()).throw(AssertionError("sent")))
    monkeypatch.setenv("SERPAPI_KEY", "test")

    for _ in range(2):  # second run appends without a second header
        assert fw.main(["--dry-run", "--config", str(cfg_path), "--today", "2026-12-03"]) == 0

    rows = list(csv.DictReader(log.open()))
    assert len(rows) == calls["search"] == 96  # 48 trips x 2 runs, one row each
    phx = next(r for r in rows if r["destination"] == "PHX")
    assert phx["price"] == "412" and phx["stops"] == "0" and phx["days_out"] == "28"
    assert phx["google_price_level"] == "high" and phx["google_typical_high"] == "335"
    assert next(r for r in rows if r["destination"] == "RNO")["note"].startswith("error: boom")


def test_message_sorts_same_trip_by_price(monkeypatch):
    monkeypatch.setattr(fw, "shorten_link", lambda url: url)
    trip = fw.Trip("PHX", dt.date(2027, 1, 14), dt.date(2027, 1, 17), "Thu-Sun")
    msg = fw.build_message([(trip, fare(367)), (trip, fare(289))], CFG)
    assert msg.index("$289") < msg.index("$367")
    assert msg.isascii()  # plain ASCII keeps the URL-encoded message short
    assert "1/14-1/17" in msg
    assert "google.com/travel/flights" in msg


def test_one_link_per_destination(monkeypatch):
    monkeypatch.setattr(fw, "shorten_link", lambda url: url)
    phx1 = fw.Trip("PHX", dt.date(2027, 1, 14), dt.date(2027, 1, 17), "Thu-Sun")
    phx2 = fw.Trip("PHX", dt.date(2027, 1, 21), dt.date(2027, 1, 26), "Thu-Tue")
    slc = fw.Trip("SLC", dt.date(2027, 1, 14), dt.date(2027, 1, 17), "Thu-Sun")
    msg = fw.build_message([(phx1, fare(350)), (phx2, fare(250)), (slc, fare(300))], CFG)
    assert msg.count("google.com/travel/flights") == 2
    assert msg.index("NYC->PHX") < msg.index("NYC->SLC")  # cheapest destination first
    phx_link = fw.google_flights_link(phx2)  # PHX link uses its cheapest dates
    assert phx_link in msg and fw.google_flights_link(phx1) not in msg


def test_fits_as_many_fares_as_the_limit_allows(monkeypatch):
    monkeypatch.setattr(fw, "shorten_link", lambda url: "https://is.gd/x")
    trips = [fw.Trip(d, dt.date(2027, 1, 14) + dt.timedelta(weeks=w), dt.date(2027, 1, 17) + dt.timedelta(weeks=w), "Thu-Sun")
             for d in ("PHX", "SLC", "AUS") for w in range(10)]
    hits = [(t, fare(200 + i)) for i, t in enumerate(trips)]
    msg = fw.build_message(hits, {**CFG, "max_message_chars": 600, "max_trips_per_destination": 10})
    assert len(msg.encode()) <= 600
    shown = msg.count("$2")
    assert shown > 5 and f"+{len(hits) - shown} more" in msg
    full = fw.build_message(hits, {**CFG, "max_message_chars": 100000, "max_trips_per_destination": 10})
    assert "more in the GitHub" not in full and full.count("https://is.gd/x") == 3


def test_keeps_3_cheapest_trips_per_destination_listed_by_date(monkeypatch):
    monkeypatch.setattr(fw, "shorten_link", lambda url: "https://is.gd/x")
    def phx(week, pattern="Thu-Sun"):
        d = dt.date(2027, 1, 14) + dt.timedelta(weeks=week)
        return fw.Trip("PHX", d, d + dt.timedelta(days=3 if pattern == "Thu-Sun" else 5), pattern)
    hits = [(phx(0), fare(390)), (phx(1), fare(250)), (phx(2), fare(310)),
            (phx(3), fare(250)), (phx(3, "Thu-Tue"), fare(250)), (phx(4), fare(395))]
    msg = fw.build_message(hits, {**CFG, "max_message_chars": 100000})
    lines = [l for l in msg.splitlines() if l.startswith("$")]
    # Cheapest 3: the three $250 fares (the $310 and higher are dropped), listed by date.
    assert lines == ["$250 EWR 1/21-1/24 | United",
                     "$250 EWR 2/4-2/7 | United",
                     "$250 EWR 2/4-2/9 | United"]
    assert "6 trip(s)" in msg and "+3 more" in msg


def test_cap_applies_per_destination(monkeypatch):
    monkeypatch.setattr(fw, "shorten_link", lambda url: "https://is.gd/x")
    trips = [fw.Trip(d, dt.date(2027, 1, 14) + dt.timedelta(weeks=w), dt.date(2027, 1, 17) + dt.timedelta(weeks=w), "Thu-Sun")
             for d in ("PHX", "SLC") for w in range(5)]
    hits = [(t, fare(200 + i)) for i, t in enumerate(trips)]
    msg = fw.build_message(hits, {**CFG, "max_message_chars": 100000})
    phx = msg.split("NYC->SLC")[0]
    assert phx.count("$2") == 3 and msg.count("$2") == 6
    assert "$200" in phx and "$203" not in msg and "$205" in msg


# ---- link shortening ----

class FakeResp:
    def __init__(self, status, text):
        self.status_code, self.text = status, text


def test_link_uses_plus_for_spaces():
    trip = fw.Trip("PHX", dt.date(2027, 1, 14), dt.date(2027, 1, 17), "Thu-Sun")
    link = fw.google_flights_link(trip)
    assert "%20" not in link and "Flights+to+PHX+from+NYC" in link


def test_message_uses_short_link_once_per_trip(monkeypatch):
    calls = []
    def fake_get(url, params, timeout):
        calls.append(params["url"])
        return FakeResp(200, "https://is.gd/abc123\n")
    monkeypatch.setattr(fw.requests, "get", fake_get)
    trip = fw.Trip("PHX", dt.date(2027, 1, 14), dt.date(2027, 1, 17), "Thu-Sun")
    msg = fw.build_message([(trip, fare(367)), (trip, fare(289))], CFG)
    assert msg.count("https://is.gd/abc123") == 1
    assert len(calls) == 1
    assert "google.com/travel/flights" not in msg


def test_shortener_failure_falls_back_to_full_link(monkeypatch):
    def boom(*a, **k):
        raise fw.requests.ConnectionError("down")
    monkeypatch.setattr(fw.requests, "get", boom)
    assert fw.shorten_link("https://example.com/long") == "https://example.com/long"
    monkeypatch.setattr(fw.requests, "get", lambda *a, **k: FakeResp(200, "Error: rate limited"))
    assert fw.shorten_link("https://example.com/long") == "https://example.com/long"


def test_shortening_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(fw, "shorten_link", lambda url: (_ for _ in ()).throw(AssertionError("called")))
    trip = fw.Trip("PHX", dt.date(2027, 1, 14), dt.date(2027, 1, 17), "Thu-Sun")
    msg = fw.build_message([(trip, fare(289))], {**CFG, "shorten_links": False})
    assert "google.com/travel/flights" in msg


def test_one_stop_fares_show_travel_time():
    trip = fw.Trip("PHX", dt.date(2027, 1, 14), dt.date(2027, 1, 19), "Thu-Tue")
    assert fw.fare_line(trip, fare(250), CFG) == "$250 EWR 1/14-1/19 | United"
    assert fw.fare_line(trip, fare(350, stops=1, minutes=510), CFG).endswith("| United | 1 stop 8h30")
