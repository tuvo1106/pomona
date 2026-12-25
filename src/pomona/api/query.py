"""Query building and reads shared by the API's endpoint modules: the date-range WHERE
clause, bucket expressions, deduplicated totals, partial-bucket marking, and the span of dates
the database holds.
"""

import threading
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from pomona.db import earliest_data_date, latest_data_date
from pomona.dedup import IntervalRecord, dedup_nonoverlapping, nightly_totals, sum_by_bucket

# Validated by FastAPI from the annotation, so an unknown value is a 422 before the handler runs.
Bucket = Literal["day", "week", "month"]


def bucket_expr(column: str, bucket: Bucket) -> str:
    """SQL bucket expression for the (non-dedup) endpoints that aggregate directly in SQL."""
    if bucket == "week":
        return f"date({column}, '-' || ((strftime('%w', {column}) + 6) % 7) || ' days')"
    if bucket == "month":
        return f"strftime('%Y-%m-01', {column})"
    return column  # day


ACTIVE_ENERGY = "HKQuantityTypeIdentifierActiveEnergyBurned"
WALKING_RUNNING_DISTANCE = "HKQuantityTypeIdentifierDistanceWalkingRunning"
EXERCISE_TIME = "HKQuantityTypeIdentifierAppleExerciseTime"
STEP_COUNT = "HKQuantityTypeIdentifierStepCount"
BODY_MASS = "HKQuantityTypeIdentifierBodyMass"
HEART_RATE = "HKQuantityTypeIdentifierHeartRate"
RESTING_HR = "HKQuantityTypeIdentifierRestingHeartRate"
VO2_MAX = "HKQuantityTypeIdentifierVO2Max"
SLEEP_ANALYSIS = "HKCategoryTypeIdentifierSleepAnalysis"
BP_SYSTOLIC = "HKQuantityTypeIdentifierBloodPressureSystolic"
BP_DIASTOLIC = "HKQuantityTypeIdentifierBloodPressureDiastolic"
HRV_SDNN = "HKQuantityTypeIdentifierHeartRateVariabilitySDNN"


def where_clause(
    column: str,
    start: str | None,
    end: str | None,
    conditions: list[str] | None = None,
    params: list | None = None,
) -> tuple[str, list]:
    """A `WHERE` clause ANDing `conditions` with an inclusive date range on `column`, and its
    parameters (`params` first, for the placeholders in `conditions`). An empty string when
    there's nothing to filter on, so it can be dropped straight into a query.

    Lists, not any sequence: a bare string would be split into one condition (or one bound
    parameter) per character.
    """
    where = list(conditions or [])
    all_params = list(params or [])
    if start:
        where.append(f"{column} >= ?")
        all_params.append(start)
    if end:
        where.append(f"{column} <= ?")
        all_params.append(end)
    return (f"WHERE {' AND '.join(where)}" if where else ""), all_params


ASLEEP = "value_text LIKE 'HKCategoryValueSleepAnalysisAsleep%'"

# Systolic and diastolic are separate record types; averaged side by side over one scan.
BP_AVERAGES = f"""
    AVG(CASE WHEN type = '{BP_SYSTOLIC}' THEN value_num END) AS systolic,
    AVG(CASE WHEN type = '{BP_DIASTOLIC}' THEN value_num END) AS diastolic
"""


def deduped_totals(
    conn, metric_type: str, start: str | None, end: str | None, bucket: Bucket
) -> dict[str, float]:
    """A cumulative metric's total per bucket, deduplicated across sources first.

    Cumulative metrics (steps, energy, distance, ...) are independently logged by every
    source that tracks them, so a naive SUM double-counts overlapping devices -- dedupe by
    time window first. See dedup.py.
    """
    where_sql, params = where_clause(
        "start_local_date", start, end, ["type = ?", "value_num IS NOT NULL"], [metric_type]
    )
    rows = conn.execute(
        f"SELECT start_date, end_date, value_num, start_local_date "
        f"FROM records {where_sql} ORDER BY start_date",
        params,
    ).fetchall()
    intervals = [
        IntervalRecord(
            row["start_date"], row["end_date"], row["value_num"], row["start_local_date"]
        )
        for row in rows
    ]
    return sum_by_bucket(dedup_nonoverlapping(intervals), bucket)


# Daily totals that fall short on a day the watch was barely worn. That includes steps and
# distance: a phone isn't always carried, so on its own it misses a good share of them. The rule
# looks only at wear, never at the total, since dropping just the low days would bias the average
# upwards.
WEAR_DEPENDENT = {STEP_COUNT, WALKING_RUNNING_DISTANCE, ACTIVE_ENERGY, EXERCISE_TIME}
# Fewer awake hours than this with any heart rate, and the watch wasn't on for enough of the day.
LOW_WEAR_HOURS = 7
# Low wear is only a gap in the data if the watch was normally worn at the time: on more than
# half of the days this far either side. Through a stretch with the watch in a drawer the phone was
# the tracker, and leaving those days out would leave almost nothing.
WEAR_WINDOW_DAYS = 14


def low_wear_days(conn, start: str | None, end: str | None) -> set[str]:
    """Local dates in range when a normally worn watch was on for under LOW_WEAR_HOURS awake.

    Never the newest data date: that day is still in progress, which is why its hours are few.

    Wear is counted in hours holding a heart rate reading. Hours asleep are left out rather than
    counting only "daytime" ones, because records carry no UTC offset to tell the time of day by.
    """
    window_start = _shift_day(start, -WEAR_WINDOW_DAYS)
    window_end = _shift_day(end, WEAR_WINDOW_DAYS)
    oldest, newest = data_span(conn)
    first = max((d for d in map(_parse_day, (window_start, oldest)) if d), default=None)
    last = min((d for d in map(_parse_day, (window_end, newest)) if d), default=None)
    if first is None or last is None:
        return set()

    # One reading per hour is picked from idx_records_type_start alone, and only those rows are
    # looked up for their date: reading the date off every row is ~20x more table lookups. CROSS
    # JOIN fixes that order; left to choose, SQLite rescans every reading once per hour. The
    # epoch bounds are a day wide of the dates, to cover any UTC offset.
    epoch = date(1970, 1, 1)
    bounds = [((first - epoch).days - 1) * 86400, ((last - epoch).days + 2) * 86400]
    readings = conn.execute(
        """
        SELECT DISTINCT r.start_local_date AS day, r.start_date / 3600 AS hour
        FROM (
            SELECT MIN(start_date) AS at FROM records
            WHERE type = ? AND start_date BETWEEN ? AND ?
            GROUP BY start_date / 3600
        ) hourly
        CROSS JOIN records r ON r.type = ? AND r.start_date = hourly.at
        """,
        [HEART_RATE, *bounds, HEART_RATE],
    ).fetchall()
    asleep_hours = {
        hour
        for segment in conn.execute(
            f"SELECT start_date, end_date FROM records "
            f"WHERE type = ? AND start_date BETWEEN ? AND ? AND {ASLEEP}",
            [SLEEP_ANALYSIS, *bounds],
        )
        for hour in range(segment["start_date"] // 3600, segment["end_date"] // 3600 + 1)
        if segment["start_date"] <= hour * 3600 + 1800 < segment["end_date"]
    }
    hours_worn = Counter(r["day"] for r in readings if r["hour"] not in asleep_hours)

    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    worn = [hours_worn[day.isoformat()] >= LOW_WEAR_HOURS for day in days]
    low = set()
    for i, day in enumerate(days):
        key = day.isoformat()
        if worn[i] or key == newest or (start and key < start) or (end and key > end):
            continue
        around = worn[max(0, i - WEAR_WINDOW_DAYS) : i + WEAR_WINDOW_DAYS + 1]
        # Less one for the day itself, which is known not to count as worn.
        if sum(around) * 2 > len(around) - 1:
            low.add(key)
    return low


def average_complete(values: Iterable[tuple[float, bool]]) -> tuple[float | None, int]:
    """(mean, number left out) of (value, is_partial) pairs, over the complete ones only.

    Falls back to every value, leaving none out, when they're all partial: a range holding just
    one cut-short night or day should still report the number it has.
    """
    values = list(values)
    counted = [v for v, partial in values if not partial] or [v for v, _ in values]
    if not counted:
        return None, 0
    return sum(counted) / len(counted), len(values) - len(counted)


# When a night counts as cut short by the watch rather than by waking up: it's under
# SHORT_NIGHT_SECONDS *and* the watch stopped (see _watch_stopped). Neither is enough alone. A
# short night with the watch still recording is a genuinely bad night and must count, and a
# watch that stops after a full night was just taken off in the morning.
SHORT_NIGHT_SECONDS = 5 * 3600
# A worn watch samples heart rate every few minutes, so a silence this long means it's off.
WATCH_SILENCE_SECONDS = 2 * 3600
# How recently heart rate must have been recorded for its stopping to mean anything. Without
# this, sleep tracked with no watch at all would look like a watch that died.
WATCH_WORN_WITHIN_SECONDS = 3600
# The silence may start this long after the last asleep segment: a brief waking can come between
# them before the battery goes.
SILENCE_GRACE_SECONDS = 30 * 60
# Steps between the end of sleep and this long after the watch goes quiet mean its wearer got up
# and took it off, so the short night is real. A trip to the bathroom before the battery dies
# looks the same; the tie goes to counting the night rather than hiding a bad one.
AWAKE_WITHIN_SECONDS = 3600


@dataclass(frozen=True, slots=True)
class Night:
    seconds: float
    # "in_progress": a short total keyed to the newest data date, whose evening hasn't been slept
    # yet, so it's likely a nap or the start of a night. (A full-length one is last night's
    # sleep, begun after midnight.) "incomplete": the watch stopped mid-night.
    partial: Literal["in_progress", "incomplete"] | None


def average_night(nights: Iterable[Night]) -> tuple[float | None, int]:
    """(mean seconds asleep, number of nights left out) -- see `average_complete`."""
    return average_complete((n.seconds, n.partial is not None) for n in nights)


def _watch_stopped(conn, sleep_end: int) -> bool:
    """Whether the watch stopped recording around `sleep_end` with its wearer still asleep."""

    # Each is a lookup on idx_records_type_start.
    def reading(select: str, metric_type: str, condition: str = "", *params: int) -> int | None:
        return conn.execute(
            f"SELECT {select}(start_date) FROM records WHERE type = ? {condition}",
            [metric_type, *params],
        ).fetchone()[0]

    grace_end = sleep_end + SILENCE_GRACE_SECONDS
    last = reading("MAX", HEART_RATE, "AND start_date <= ?", grace_end)
    if last is None or sleep_end - last > WATCH_WORN_WITHIN_SECONDS:
        return False
    silent_from = max(last, sleep_end)
    silent_until = reading("MIN", HEART_RATE, "AND start_date > ?", grace_end)
    if silent_until is None:
        # No later heart rate: either the export ends here, or the phone carried on without the
        # watch, which its steps show.
        silent_until = reading("MAX", STEP_COUNT)
    if silent_until is None or silent_until - silent_from < WATCH_SILENCE_SECONDS:
        return False
    steps = reading(
        "MIN",
        STEP_COUNT,
        "AND start_date > ? AND start_date <= ?",
        sleep_end,
        silent_from + AWAKE_WITHIN_SECONDS,
    )
    return steps is None


def _shift_day(value: str | None, days: int) -> str | None:
    """`value` moved by `days`, or unchanged if it's absent, not a date, or can't be moved."""
    day = _parse_day(value)
    try:
        return (day + timedelta(days=days)).isoformat() if day else value
    except OverflowError:
        return value


def nightly_sleep(conn, start: str | None, end: str | None) -> dict[str, Night]:
    """Time asleep per night, keyed by the evening the night began (see nightly_totals), with
    nights that weren't fully recorded marked `partial`.

    Deduplicated the same way cumulative metrics are (see dedup.py): iPhone and Watch can
    both log overlapping sleep segments for the same night, so a naive SUM would double-count
    the overlap.
    """
    # Read a day past each end, then keep the nights that began in range. Filtering segments
    # by date instead cuts the nights at the edges at midnight: the last loses its morning, and
    # the tail of the night before the range is counted as sleep on the first day.
    where_sql, params = where_clause(
        "start_local_date",
        _shift_day(start, -1),
        _shift_day(end, 1),
        ["type = ?", ASLEEP],
        [SLEEP_ANALYSIS],
    )
    rows = conn.execute(
        f"SELECT start_date, end_date, start_local_date FROM records "
        f"{where_sql} ORDER BY start_date",
        params,
    ).fetchall()
    intervals = [
        IntervalRecord(
            row["start_date"],
            row["end_date"],
            row["end_date"] - row["start_date"],
            row["start_local_date"],
        )
        for row in rows
    ]
    _, latest = data_span(conn)
    nights = {}
    for date_key, total in nightly_totals(dedup_nonoverlapping(intervals)).items():
        if (start and date_key < start) or (end and date_key > end):
            continue
        partial = None
        if total.seconds < SHORT_NIGHT_SECONDS:
            if date_key == latest:
                partial = "in_progress"
            elif _watch_stopped(conn, total.main_end):
                partial = "incomplete"
        nights[date_key] = Night(total.seconds, partial)
    return nights


def _parse_day(value: str | None) -> date | None:
    """A YYYY-MM-DD query param as a date, or None if absent or malformed -- the partial-
    bucket marking is an extra, so a bad param degrades to "no marking", never a 500.
    """
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def next_month(day: date) -> date:
    """The 1st of the month after `day`'s."""
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def bucket_last_day(first_day: date, bucket: Bucket) -> date:
    """The last calendar day covered by the bucket that starts on `first_day`."""
    if bucket == "week":
        return first_day + timedelta(days=6)
    if bucket == "month":
        return next_month(first_day) - timedelta(days=1)
    return first_day


def mark_partial_buckets(
    points: list[dict],
    bucket: Bucket,
    start: str | None,
    end: str | None,
    latest: str | None,
    earliest: str | None,
) -> None:
    """Sets `partial` on each point of a cumulative series: "in_progress", "truncated" or None.

    A bucket that only covers part of its period reads as a steep drop in any summed metric
    (the week isn't over yet, so its total is a fraction of a normal week's), and the chart
    labels exactly that point. Marking it lets the frontend de-emphasize it:
    - "in_progress": the bucket holds the newest data date. That day is assumed to still be
      recording -- an export is usually taken partway through a day -- the same assumption
      `/api/overview` makes for its "partial_day" case. Daily buckets included: ranges are
      anchored to the newest data date, so the last daily point is usually that partial day.
    - "truncated": the bucket is cut short by something other than time still to come -- it
      begins before the range or before the first day with any data, it runs past a range
      `end` that stops short of the data, or it lies entirely past the newest data date. A
      bucket short at both ends is "in_progress": the period is still running.

    The bounds are the export's, not the series': a metric's own first/last record conflates
    "stopped logging" with "logs sparsely" (a Monday-only metric's final week is complete,
    not partial), so per-metric bounds would dash and unlabel buckets that are perfectly
    representative. A discontinued metric's last bucket therefore stays unmarked -- its dip
    is a real historical fact about that week, not an artifact of the export being taken
    mid-period.

    Only cumulative series get this (sums and counts); an average over part of a period is
    still a fair average, so avg-mode series are left unmarked.
    """
    start_day, end_day = _parse_day(start), _parse_day(end)
    latest_day, earliest_day = _parse_day(latest), _parse_day(earliest)
    # A bucket that starts before the range OR before any data exists is equally partial --
    # the all-time range sends no `start`, so without `earliest` its first bucket dips unmarked.
    lower_bound = max((d for d in (start_day, earliest_day) if d), default=None)
    for point in points:
        first_day = _parse_day(point["date"])
        if first_day is None:
            point["partial"] = None
            continue
        last_day = bucket_last_day(first_day, bucket)
        holds_latest = bool(latest_day and first_day <= latest_day <= last_day)
        # `end` only truncates when it stops short of the data. The frontend's preset ranges
        # send end == the newest data date, so testing this first would caption every
        # "in progress" bucket as "truncated" instead -- the very case UI-02 is about.
        end_cuts = bool(
            end_day and last_day > end_day and (latest_day is None or end_day < latest_day)
        )
        if end_cuts:
            point["partial"] = "truncated"
        elif holds_latest:
            # Tested before the head cut: a bucket can be short at both ends (all-time on a
            # database whose data starts mid-bucket and ends in the same one), and "in
            # progress" is the more useful caption when the period is still running.
            point["partial"] = "in_progress"
        elif lower_bound and first_day < lower_bound:
            point["partial"] = "truncated"
        elif latest_day and first_day > latest_day:
            # Entirely past the newest date the database records -- e.g. rows added since the
            # span was stored, so the bucket holds only part of what will eventually be there.
            point["partial"] = "truncated"
        else:
            point["partial"] = None


# Live fallback results of `data_span`, keyed by (database file, ingested_at). Every
# cumulative chart asks for the newest data date, so without this a database ingested before
# `earliest_date`/`latest_date` were stored would re-scan `records` once per chart per load.
# ingested_at changes on every ingest -- the only writer -- so a stale entry is never hit.
_live_span_cache: dict[tuple[str, str], tuple[str | None, str | None]] = {}
_live_span_lock = threading.Lock()


def data_span(conn) -> tuple[str | None, str | None]:
    """(earliest, latest) local dates with data, from `ingest_meta` where ingest stores them,
    falling back to computing each live for a database ingested before its key existed (both
    are full index scans of `records` on a real export -- see db.latest_data_date). The live
    result is cached per ingest, when the database records one.
    """
    stored = {
        row["key"]: row["value"]
        for row in conn.execute(
            "SELECT key, value FROM ingest_meta "
            "WHERE key IN ('earliest_date', 'latest_date', 'ingested_at')"
        )
    }
    if "earliest_date" in stored and "latest_date" in stored:
        # Each is stored as "" when the ingest had no dated data at all.
        return stored["earliest_date"] or None, stored["latest_date"] or None

    def compute() -> tuple[str | None, str | None]:
        earliest = (
            stored["earliest_date"] or None
            if "earliest_date" in stored
            else earliest_data_date(conn)
        )
        latest = (
            stored["latest_date"] or None if "latest_date" in stored else latest_data_date(conn)
        )
        return earliest, latest

    ingested_at = stored.get("ingested_at")
    if not ingested_at:
        # Not built by `pomona ingest` (e.g. a test fixture), so there's no ingest
        # identity to key a cache on -- always compute.
        return compute()
    cache_key = (conn.execute("PRAGMA database_list").fetchone()[2], ingested_at)
    with _live_span_lock:
        if cache_key not in _live_span_cache:
            _live_span_cache[cache_key] = compute()
        return _live_span_cache[cache_key]
