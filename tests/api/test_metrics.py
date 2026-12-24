from datetime import UTC, datetime

import pytest

from tests.conftest import writing


class TestMetricTypes:
    def test_returns_a_row_per_distinct_type_with_counts(self, client):
        response = client.get("/api/metric-types")
        assert response.status_code == 200
        by_type = {row["type"]: row for row in response.json()}
        assert by_type["HKQuantityTypeIdentifierStepCount"]["count"] == 6
        assert by_type["HKQuantityTypeIdentifierHeartRate"]["count"] == 1
        assert by_type["HKQuantityTypeIdentifierBloodPressureSystolic"]["count"] == 1

    def test_date_range_excludes_types_with_no_data_in_that_window(self, client):
        # The +0100-offset StepCount record lands on 2026-03-10, the only data that far
        # back -- everything else in the fixture is 2026-08-01/02.
        response = client.get("/api/metric-types?start=2026-03-01&end=2026-03-31")
        types = {row["type"] for row in response.json()}
        assert types == {"HKQuantityTypeIdentifierStepCount"}


class TestMetricTimeseries:
    def test_sum_metric_buckets_and_sums_per_day(self, client):
        response = client.get(
            "/api/metrics/HKQuantityTypeIdentifierStepCount/timeseries?bucket=day"
        )
        assert response.status_code == 200
        body = response.json()
        assert body["metric_type"] == "HKQuantityTypeIdentifierStepCount"
        assert body["unit"] == "count"
        assert body["aggregation_mode"] == "sum"
        points = {p["date"]: p["value"] for p in body["points"]}
        assert points["2026-08-01"] == 579.0  # 123 + 456
        assert points["2026-03-10"] == 789.0

    def test_sum_metric_deduplicates_overlapping_sources_per_day(self, client):
        # Fixture 2026-08-05: iPhone 08:00-08:10 (1000), Watch 08:05-08:15 (800, overlaps
        # -> dropped), Watch 09:00-09:10 (300, no overlap -> kept). Naive sum would be 2100.
        response = client.get(
            "/api/metrics/HKQuantityTypeIdentifierStepCount/timeseries?bucket=day"
        )
        points = {p["date"]: p["value"] for p in response.json()["points"]}
        assert points["2026-08-05"] == 1300.0

    def test_avg_metric_averages_per_day(self, client):
        response = client.get(
            "/api/metrics/HKQuantityTypeIdentifierHeartRate/timeseries?bucket=day"
        )
        body = response.json()
        assert body["aggregation_mode"] == "avg"
        points = {p["date"]: p["value"] for p in body["points"]}
        assert points["2026-08-01"] == 62.0

    def test_date_range_filter_excludes_points_outside_range(self, client):
        response = client.get(
            "/api/metrics/HKQuantityTypeIdentifierStepCount/timeseries"
            "?start=2026-08-01&end=2026-08-31"
        )
        dates = {p["date"] for p in response.json()["points"]}
        assert dates == {"2026-08-01", "2026-08-05"}

    def test_unknown_metric_type_returns_empty_points_not_an_error(self, client):
        response = client.get("/api/metrics/DoesNotExist/timeseries")
        assert response.status_code == 200
        assert response.json()["points"] == []

    def test_invalid_bucket_is_a_422(self, client):
        # Every endpoint that takes a bucket validates it the same way, from the annotation.
        for path in [
            "/api/metrics/HKQuantityTypeIdentifierStepCount/timeseries",
            "/api/sleep",
            "/api/blood-pressure",
            "/api/category-metrics/HKCategoryTypeIdentifierMindfulSession/timeseries?mode=count",
        ]:
            sep = "&" if "?" in path else "?"
            assert client.get(f"{path}{sep}bucket=year").status_code == 422, path

    def test_unit_is_the_most_common_one_within_the_requested_window(self, client, seeded_db_path):
        # A metric's unit can change over time (weight logged in lb, then kg). The label
        # must describe the window actually plotted, not whichever row SQLite happened to
        # reach first across all of history.
        with writing(seeded_db_path) as conn:
            conn.executemany(
                "INSERT INTO records "
                "(type, value_text, value_num, unit, start_date, end_date, start_local_date) "
                "VALUES ('HKQuantityTypeIdentifierBodyMass', ?, ?, ?, 0, 0, ?)",
                [
                    ("180", 180.0, "lb", "2020-01-01"),
                    ("179", 179.0, "lb", "2020-01-02"),
                    ("178", 178.0, "lb", "2020-01-03"),
                    ("80", 80.0, "kg", "2026-08-01"),
                ],
            )

        base = "/api/metrics/HKQuantityTypeIdentifierBodyMass/timeseries"
        assert client.get(f"{base}?start=2026-01-01&end=2026-12-31").json()["unit"] == "kg"
        assert client.get(f"{base}?start=2020-01-01&end=2020-12-31").json()["unit"] == "lb"
        # Unbounded: lb wins on count, rather than being an arbitrary pick.
        assert client.get(base).json()["unit"] == "lb"


class TestSleep:
    def test_returns_daily_asleep_hours(self, client):
        response = client.get("/api/sleep")
        assert response.status_code == 200
        points = {p["date"]: p["hours"] for p in response.json()["points"]}
        # 2026-08-01 23:00 -> 2026-08-02 06:30, bucketed under its own start_local_date.
        assert points["2026-08-01"] == 7.5

    def test_deduplicates_overlapping_sources_per_night(self, client):
        # Fixture 2026-08-05: iPhone 20:00-23:00 (3h), Watch 22:00-23:30 (1.5h, overlaps
        # -> dropped), Watch 23:00-23:30 (0.5h, no overlap -> kept). Naive sum would be 5h.
        response = client.get("/api/sleep")
        points = {p["date"]: p["hours"] for p in response.json()["points"]}
        assert points["2026-08-05"] == 3.5

    def test_date_range_filter(self, client):
        response = client.get("/api/sleep?start=2026-08-06")
        assert response.json()["points"] == []

    def test_month_bucket_is_average_night_not_sum(self, client):
        # Two nights in August: 7.5h (08-01) and 3.5h (08-05, after dedup). Summing would
        # report 11h for the month; the average night is 5.5h.
        response = client.get("/api/sleep?bucket=month")
        assert response.json()["points"] == [
            {"date": "2026-08-01", "hours": 5.5, "partial": None, "partial_nights": 0}
        ]

    def test_week_bucket_averages_only_nights_in_that_week(self, client):
        # 08-01 is a Saturday (week of 07-27), 08-05 a Wednesday (week of 08-03): one night
        # each, so each week's average is just that night.
        response = client.get("/api/sleep?bucket=week")
        points = {p["date"]: p["hours"] for p in response.json()["points"]}
        assert points == {"2026-07-27": 7.5, "2026-08-03": 3.5}

    def test_month_average_matches_overview_avg_sleep(self, client):
        month = client.get("/api/sleep?bucket=month").json()["points"][0]["hours"]
        assert month == client.get("/api/overview").json()["avg_sleep_hours"]


class TestPartialNights:
    """Nights the watch didn't fully record, in June 2026 (clear of the fixture's own data)."""

    @pytest.fixture
    def add_night(self, seeded_db_path):
        def epoch(day: int, hour: float) -> int:
            return int(datetime(2026, 6, day, tzinfo=UTC).timestamp() + hour * 3600)

        def add(day: int, hours: float, *, hr_before=True, hr_after: float | None = 0.1):
            """A night from 22:00 on `day`, with heart rate resuming `hr_after` hours later and
            continuing for a few hours."""
            wake = 22 + hours
            readings = [wake - 0.1] if hr_before else []
            if hr_after is not None:
                readings += [wake + hr_after + i / 4 for i in range(16)]
            with writing(seeded_db_path) as conn:
                conn.executemany(
                    "INSERT INTO records (type, value_text, value_num, start_date, end_date, "
                    "start_local_date) VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (
                            "HKCategoryTypeIdentifierSleepAnalysis",
                            "HKCategoryValueSleepAnalysisAsleepCore",
                            None,
                            epoch(day, a),
                            epoch(day, b),
                            f"2026-06-{day + (a >= 24):02d}",
                        )
                        for a, b in [(22, min(wake, 24)), (24, wake)]
                        if b > a
                    ]
                    + [
                        (
                            "HKQuantityTypeIdentifierHeartRate",
                            None,
                            60,
                            epoch(day, h),
                            epoch(day, h),
                            f"2026-06-{day + int(h // 24):02d}",
                        )
                        for h in readings
                    ],
                )

        return add

    JUNE = "start=2026-06-01&end=2026-06-30"

    def _partials(self, client):
        points = client.get(f"/api/sleep?{self.JUNE}").json()["points"]
        return {p["date"][-2:]: p["partial"] for p in points}

    def test_watch_dying_mid_night_is_excluded_from_averages(self, client, add_night):
        add_night(2, 8)
        add_night(3, 2, hr_after=6)
        assert self._partials(client) == {"02": None, "03": "incomplete"}
        month = client.get(f"/api/sleep?{self.JUNE}&bucket=month").json()["points"]
        assert month == [{"date": "2026-06-01", "hours": 8.0, "partial": None, "partial_nights": 1}]
        overview = client.get(f"/api/overview?{self.JUNE}").json()
        assert overview["avg_sleep_hours"] == 8.0
        assert overview["sleep_nights_excluded"] == 1

    def test_a_genuinely_short_night_still_counts(self, client, add_night):
        add_night(3, 2)
        assert self._partials(client) == {"03": None}

    def test_taking_the_watch_off_after_a_full_night_still_counts(self, client, add_night):
        add_night(3, 7, hr_after=6)
        assert self._partials(client) == {"03": None}

    def test_sleep_tracked_without_heart_rate_still_counts(self, client, add_night):
        add_night(3, 2, hr_before=False, hr_after=6)
        assert self._partials(client) == {"03": None}

    def test_only_incomplete_nights_still_report_their_hours(self, client, add_night):
        add_night(3, 2, hr_after=6)
        overview = client.get(f"/api/overview?{self.JUNE}").json()
        assert overview["avg_sleep_hours"] == 2.0
        assert overview["sleep_nights_excluded"] == 0

    def test_sleep_on_the_newest_data_date_is_in_progress(self, client, add_night, seeded_db_path):
        add_night(3, 8)
        add_night(4, 1.5)
        with writing(seeded_db_path) as conn:
            conn.executemany(
                "INSERT INTO ingest_meta (key, value) VALUES (?, ?)",
                [("earliest_date", "2026-03-10"), ("latest_date", "2026-06-04")],
            )
        assert self._partials(client) == {"03": None, "04": "in_progress"}
        assert client.get(f"/api/overview?{self.JUNE}").json()["avg_sleep_hours"] == 8.0

    @pytest.fixture
    def add_records(self, seeded_db_path):
        """Adds one-minute records of `metric` at each UTC (day, hour) in June."""

        def add(metric: str, *times: tuple[int, float]):
            with writing(seeded_db_path) as conn:
                for day, hour in times:
                    at = int(datetime(2026, 6, day, tzinfo=UTC).timestamp() + hour * 3600)
                    conn.execute(
                        "INSERT INTO records (type, value_num, start_date, end_date, "
                        "start_local_date) VALUES (?, 60, ?, ?, ?)",
                        (f"HKQuantityTypeIdentifier{metric}", at, at + 60, f"2026-06-{day:02d}"),
                    )

        return add

    def _add_sleep(self, db_path, day: int, start: float, end: float):
        midnight = datetime(2026, 6, day, tzinfo=UTC).timestamp()
        with writing(db_path) as conn:
            conn.execute(
                "INSERT INTO records (type, value_text, start_date, end_date, start_local_date) "
                "VALUES ('HKCategoryTypeIdentifierSleepAnalysis', "
                "'HKCategoryValueSleepAnalysisAsleepCore', ?, ?, ?)",
                (int(midnight + start * 3600), int(midnight + end * 3600), f"2026-06-{day:02d}"),
            )

    def test_a_brief_waking_before_the_watch_dies_is_still_incomplete(
        self, client, add_night, add_records
    ):
        add_night(3, 2, hr_after=6)
        add_records("HeartRate", (4, 0.1))
        assert self._partials(client) == {"03": "incomplete"}

    def test_watch_never_worn_again_before_the_export(
        self, client, add_night, add_records, seeded_db_path
    ):
        with writing(seeded_db_path) as conn:
            conn.execute("DELETE FROM records WHERE start_local_date > '2026-06-30'")
        add_night(3, 2, hr_after=None)
        assert self._partials(client) == {"03": None}  # nothing shows the export went on
        add_records("StepCount", (4, 9))
        assert self._partials(client) == {"03": "incomplete"}

    def test_getting_up_and_charging_the_watch_still_counts(self, client, add_night, add_records):
        add_night(3, 4.5, hr_after=3)
        assert self._partials(client) == {"03": "incomplete"}
        add_records("StepCount", (4, 2.75))  # 15 minutes after waking
        assert self._partials(client) == {"03": None}

    def test_steps_just_before_taking_the_watch_off_count_as_up(
        self, client, add_night, add_records
    ):
        add_night(3, 4.5, hr_after=4)
        add_records("StepCount", (4, 2.55))
        add_records("HeartRate", (4, 2.6))
        assert self._partials(client) == {"03": None}

    def test_a_later_nap_does_not_hide_an_incomplete_night(
        self, client, seeded_db_path, add_records
    ):
        self._add_sleep(seeded_db_path, 3, 0.5, 2.5)
        self._add_sleep(seeded_db_path, 3, 14, 15)
        add_records("HeartRate", (3, 2.4), (3, 9), (3, 14.9), (3, 15.1))
        assert self._partials(client) == {"03": "incomplete"}

    def test_a_full_night_begun_after_midnight_on_the_newest_date_counts(
        self, client, seeded_db_path
    ):
        self._add_sleep(seeded_db_path, 4, 0.5, 8)
        with writing(seeded_db_path) as conn:
            conn.executemany(
                "INSERT INTO ingest_meta (key, value) VALUES (?, ?)",
                [("earliest_date", "2026-03-10"), ("latest_date", "2026-06-04")],
            )
        assert self._partials(client) == {"04": None}

    def test_an_all_incomplete_bucket_counts_its_nights(self, client, add_night):
        add_night(3, 2, hr_after=6)
        month = client.get(f"/api/sleep?{self.JUNE}&bucket=month").json()["points"]
        assert month == [
            {"date": "2026-06-01", "hours": 2.0, "partial": "incomplete", "partial_nights": 1}
        ]

    def test_a_range_at_the_ends_of_the_calendar_is_not_an_error(self, client):
        assert client.get("/api/sleep?start=0001-01-01&end=9999-12-31").status_code == 200

    def test_nights_at_the_range_edges_are_not_cut_at_midnight(self, client, add_night):
        for day in (2, 3, 4):
            add_night(day, 8)
        # Not 06-02's after-midnight tail added to 06-03, nor 06-03 stopping at midnight.
        points = client.get("/api/sleep?start=2026-06-03&end=2026-06-03").json()["points"]
        assert [(p["date"], p["hours"]) for p in points] == [("2026-06-03", 8.0)]


class TestBloodPressure:
    def test_returns_daily_systolic_and_diastolic(self, client):
        response = client.get("/api/blood-pressure")
        assert response.status_code == 200
        points = response.json()["points"]
        assert len(points) == 1
        assert points[0]["date"] == "2026-08-01"
        assert points[0]["systolic"] == 118.0
        assert points[0]["diastolic"] == 76.0


class TestCategoryMetrics:
    def test_count_mode_counts_records_per_bucket(self, client):
        # Fixture has 2 Stood + 1 Idle apple-stand-hour records on 2026-08-01; unfiltered,
        # count mode reports all of them regardless of value.
        response = client.get(
            "/api/category-metrics/HKCategoryTypeIdentifierAppleStandHour/timeseries?mode=count"
        )
        assert response.status_code == 200
        body = response.json()
        assert body["unit"] == "events"
        points = {p["date"]: p["value"] for p in body["points"]}
        assert points["2026-08-01"] == 3

    def test_value_prefix_filters_to_only_matching_values(self, client):
        # Apple logs a stand-hour record every checked hour whether or not the user actually
        # stood ('...Stood' vs '...Idle') -- value_prefix must exclude the Idle one.
        response = client.get(
            "/api/category-metrics/HKCategoryTypeIdentifierAppleStandHour/timeseries"
            "?mode=count&value_prefix=HKCategoryValueAppleStandHourStood"
        )
        assert response.status_code == 200
        points = {p["date"]: p["value"] for p in response.json()["points"]}
        assert points["2026-08-01"] == 2

    def test_duration_mode_sums_minutes_per_bucket(self, client):
        response = client.get(
            "/api/category-metrics/HKCategoryTypeIdentifierMindfulSession/timeseries?mode=duration"
        )
        assert response.status_code == 200
        body = response.json()
        assert body["unit"] == "min"
        points = {p["date"]: p["value"] for p in body["points"]}
        assert points["2026-08-01"] == 20.0  # two 10-minute sessions

    def test_missing_mode_is_a_422(self, client):
        response = client.get(
            "/api/category-metrics/HKCategoryTypeIdentifierMindfulSession/timeseries"
        )
        assert response.status_code == 422

    def test_invalid_mode_is_a_422(self, client):
        response = client.get(
            "/api/category-metrics/HKCategoryTypeIdentifierMindfulSession/timeseries?mode=bogus"
        )
        assert response.status_code == 422


class TestActivitySummary:
    def test_returns_both_seeded_days(self, client):
        response = client.get("/api/activity-summary")
        assert response.status_code == 200
        dates = [row["date"] for row in response.json()]
        assert dates == ["2026-08-01", "2026-08-02"]
