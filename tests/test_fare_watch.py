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


def test_message_flags_hot_fares_first():
    trip = fw.Trip("PHX", dt.date(2027, 1, 14), dt.date(2027, 1, 17), "Thu-Sun")
    msg = fw.build_message([(trip, fare(367)), (trip, fare(289))], CFG)
    assert msg.index("Under $300") < msg.index("$289") < msg.index("Under $400") < msg.index("$367")
    assert "Thu 1/14–Sun 1/17" in msg
    assert "google.com/travel/flights" in msg
