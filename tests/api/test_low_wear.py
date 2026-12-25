"""Days the watch was barely worn, in June 2026 (clear of the fixture's own data)."""

from datetime import UTC, datetime

import pytest

from tests.conftest import writing

JUNE = "start=2026-06-01&end=2026-06-30"
HR = "HKQuantityTypeIdentifierHeartRate"
STEPS = "HKQuantityTypeIdentifierStepCount"


@pytest.fixture
def add_days(seeded_db_path):
    def add(wear_hours: dict[int, int], *, first_hour: int = 8, asleep: bool = False):
        """1000 steps per hour worn (100 if none), with a reading in each of those hours."""
        rows = []
        for day, hours in wear_hours.items():
            midnight = int(datetime(2026, 6, day, tzinfo=UTC).timestamp())
            start, local = midnight + first_hour * 3600, f"2026-06-{day:02d}"
            rows += [
                (HR, None, 60, start + h * 3600, start + h * 3600, local) for h in range(hours)
            ]
            rows.append((STEPS, None, hours * 1000 or 100, start, start + 60, local))
            if asleep:
                kind = "HKCategoryValueSleepAnalysisAsleepCore"
                sleep = "HKCategoryTypeIdentifierSleepAnalysis"
                rows.append((sleep, kind, None, start, start + hours * 3600, local))
        with writing(seeded_db_path) as conn:
            conn.executemany(
                "INSERT INTO records (type, value_text, value_num, start_date, end_date, "
                "start_local_date) VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )

    return add


def _marked(client, metric=STEPS, query=JUNE, bucket="day") -> list[str]:
    points = client.get(f"/api/metrics/{metric}/timeseries?{query}&bucket={bucket}").json()
    return [p["date"][-2:] for p in points["points"] if p["partial"] == "low_wear"]


def test_a_low_wear_day_among_worn_ones_is_excluded(client, add_days):
    add_days({day: 12 for day in range(1, 31)} | {15: 3, 16: 0})
    assert _marked(client) == ["15", "16"]
    body = client.get(f"/api/overview?{JUNE}").json()
    assert body["avg_daily_steps"] == 12000
    assert body["step_days_excluded"] == 2


@pytest.mark.parametrize(
    ("metric", "wear_dependent"),
    [
        ("DistanceWalkingRunning", True),
        ("ActiveEnergyBurned", True),
        ("AppleExerciseTime", True),
        ("DietaryWater", False),
    ],
)
def test_which_other_daily_totals_depend_on_wear(
    client, add_days, seeded_db_path, metric, wear_dependent
):
    add_days({day: 12 for day in range(1, 31)} | {15: 3})
    metric = f"HKQuantityTypeIdentifier{metric}"
    with writing(seeded_db_path) as conn:
        conn.execute(
            "INSERT INTO records (type, value_num, start_date, end_date, start_local_date) "
            "SELECT ?, value_num, start_date, end_date, start_local_date FROM records "
            "WHERE type = ? AND start_local_date LIKE '2026-06-%'",
            (metric, STEPS),
        )
    assert _marked(client, metric) == (["15"] if wear_dependent else [])


def test_the_threshold_is_seven_hours(client, add_days):
    add_days({day: 12 for day in range(1, 31)} | {15: 7, 16: 6})
    assert _marked(client) == ["16"]


def test_a_stretch_without_the_watch_still_counts(client, add_days):
    add_days({day: 0 for day in range(1, 31)} | {15: 12})
    assert _marked(client) == []
    body = client.get(f"/api/overview?{JUNE}").json()
    assert body["avg_daily_steps"] == pytest.approx((29 * 100 + 12000) / 30)
    assert body["step_days_excluded"] == 0


def test_the_edges_of_a_stretch_without_the_watch_still_count(client, add_days):
    # 06-15 has exactly as many worn days before it as unworn ones after.
    add_days({day: 12 if day < 15 else 0 for day in range(1, 31)})
    assert _marked(client) == []


def test_the_newest_day_is_in_progress_not_low_wear(client, add_days, seeded_db_path):
    add_days({day: 12 for day in range(1, 20)} | {20: 4})
    with writing(seeded_db_path) as conn:
        conn.executemany(
            "INSERT INTO ingest_meta (key, value) VALUES (?, ?)",
            [("earliest_date", "2026-03-10"), ("latest_date", "2026-06-20")],
        )
    assert _marked(client) == []
    body = client.get(f"/api/overview?{JUNE}").json()
    assert body["avg_daily_steps"] == 12000
    assert body["step_days_excluded"] == 0
    only = client.get("/api/overview?start=2026-06-20&end=2026-06-20").json()
    assert only["avg_daily_steps"] == 4000


def test_wearing_it_only_to_sleep_is_low_wear(client, add_days):
    add_days({day: 12 for day in range(1, 31) if day != 15})
    add_days({15: 8}, first_hour=0, asleep=True)
    assert _marked(client) == ["15"]


def test_the_surrounding_days_are_read_from_outside_the_range(client, add_days):
    add_days({day: 12 for day in range(1, 31)} | {15: 3})
    only = "start=2026-06-15&end=2026-06-15"
    assert _marked(client, query=only) == ["15"]
    # Nothing else to average, so the day still reports its own number.
    body = client.get(f"/api/overview?{only}").json()
    assert body["avg_daily_steps"] == 3000
    assert body["step_days_excluded"] == 0


def test_weekly_totals_are_not_marked(client, add_days):
    add_days({day: 12 for day in range(1, 31)} | {15: 3})
    assert _marked(client, bucket="week") == []


def test_a_range_at_the_ends_of_the_calendar_is_not_an_error(client):
    assert client.get("/api/overview?start=0001-01-01&end=9999-12-31").status_code == 200
