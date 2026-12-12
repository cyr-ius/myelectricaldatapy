"""Energy analytics: off-peak split, Tempo colours, prices and running sums.

Pure Python (no pandas). The output keeps the shape of the former pandas
implementation, one dict per row (``DataFrame.to_dict(orient="records")``):

* ``date`` is a timezone-aware :class:`datetime` (local timezone);
* a missing number is ``float("nan")``, like a pandas ``NaN``;
* columns are added in the same order (``notes``, ``tempo``, ``price``,
  ``subscription``, ``sum_price``, ``sum_value``) and every row carries all
  of them;
* sums per hour/day are correctly rounded (``math.fsum``), running sums a
  plain sequential addition like pandas' ``cumsum``. pandas' own hourly sums
  depend on its version and on NumPy's SIMD code, so a result may differ
  from it in the last bit (~1e-16 relative), never more.
"""

from calendar import monthrange
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime as dt, time, timedelta, tzinfo as _tzinfo
import logging
import math
import re
from typing import Any

from .const import ATTR_OFFPEAK, ATTR_STANDARD, TEMPO_DAYS
from .exceptions import AnalyticsError, EnedisException
from .types import TempoLabels
from .tz import get_local_timezone

logger = logging.getLogger(__name__)

NAN = float("nan")

type Row = dict[str, Any]


def _is_missing(value: Any) -> bool:
    """``None`` or ``NaN``: what pandas counts as a missing value."""
    return value is None or (isinstance(value, float) and math.isnan(value))


def _to_numeric(values: list[Any]) -> list[int] | list[float]:
    """Parse values like ``pandas.to_numeric``: ints unless one is a float."""
    parsed: list[int | float] = []
    for value in values:
        if isinstance(value, bool):
            parsed.append(int(value))
        elif isinstance(value, int | float):
            parsed.append(value)
        elif value is None:
            parsed.append(NAN)
        else:
            text = str(value)
            try:
                parsed.append(int(text))
            except ValueError:
                parsed.append(float(text))
    if any(isinstance(value, float) for value in parsed):
        return [float(value) for value in parsed]
    return [int(value) for value in parsed]


def _float_sum(values: Iterable[float]) -> float:
    """Correctly rounded sum of floats, ``NaN`` skipped like pandas."""
    return math.fsum(value for value in values if not math.isnan(value))


def _cumsum(values: list[Any]) -> list[Any]:
    """Running sum like pandas' ``cumsum``: missing values count 0, stay ``NaN``."""
    result: list[Any] = []
    total: Any = 0
    for value in values:
        if _is_missing(value):
            result.append(NAN)
            continue
        total = total + value
        result.append(total)
    return result


def _parse_time(value: str) -> time:
    """``HH:MM:SS`` (or ``HH:MM``) off-peak bound."""
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return dt.strptime(value, fmt).time()
        except ValueError:
            continue
    raise ValueError(f"Invalid off-peak bound {value!r}, expected HH:MM:SS")


class EnedisAnalytics:
    """Data analytics."""

    def __init__(
        self,
        data: Any,
        timezone: _tzinfo | None = None,
        shift_to_interval_start: bool = True,
    ) -> None:
        """Initialize the rows.

        shift_to_interval_start: move load curve timestamps from the END of
            their interval (raw Enedis) to its START. Pass False for data from
            the MyElectricalData v2 gateway, which already stamps the start.
        """
        # Resolved per instance (not at import/class-definition time) so a
        # timezone set later via tz.set_local_timezone(), or passed here
        # explicitly, is honored.
        self.local_timezone = timezone or get_local_timezone()
        try:
            if isinstance(data, list) and shift_to_interval_start:
                data = self._shift_timestamps_to_interval_start(data)
            self._rows, self._columns = self._load(data)
        except Exception as error:  # normalized below
            raise AnalyticsError(
                f"Could not read the provided data: {error}"
            ) from error

    @staticmethod
    def _load(data: Any) -> tuple[list[Row], list[str]]:
        """Return the rows and their columns (keys in order of appearance).

        A key missing from some rows is ``NaN`` there, and integers of such a
        column become floats, as in a pandas DataFrame built from the list.
        """
        if data is None:
            return [], []
        if not isinstance(data, list):
            raise TypeError(f"expected a list of readings, got {type(data).__name__}")
        columns: list[str] = []
        for item in data:
            if not isinstance(item, Mapping):
                raise TypeError(f"expected a mapping per reading, got {item!r}")
            columns.extend(key for key in item if key not in columns)
        rows: list[Row] = [dict(item) for item in data]
        for column in columns:
            if all(column in row for row in rows):
                continue
            for row in rows:
                value = row.get(column, NAN)
                if isinstance(value, int) and not isinstance(value, bool):
                    value = float(value)
                row[column] = value
        return rows, columns

    def get_data_analytics(
        self,
        convertKwh: bool = False,
        start_date: dt | None = None,
        intervals: list[tuple[str, str]] | None = None,
        groupby: bool = False,
        summary: bool = False,
        cum_value: dict[str, Any] | None = None,
        cum_price: dict[str, Any] | None = None,
        prices: dict[str, Any] | None = None,
        tempo: dict[str, TempoLabels] | None = None,
    ) -> list[Row]:
        """Return the analysed rows.

        Any failure while computing is re-raised as :class:`AnalyticsError`
        so callers only have to catch :class:`EnedisException`.
        """
        try:
            return self._get_data_analytics(
                convertKwh=convertKwh,
                start_date=start_date,
                intervals=intervals,
                groupby=groupby,
                summary=summary,
                cum_value=cum_value,
                cum_price=cum_price,
                prices=prices,
                tempo=tempo,
            )
        except EnedisException:
            raise
        except Exception as error:  # normalized below
            raise AnalyticsError(
                f"Failed to compute analytics from the provided dataset: {error}"
            ) from error

    def _get_data_analytics(
        self,
        convertKwh: bool = False,
        start_date: dt | None = None,
        intervals: list[tuple[str, str]] | None = None,
        groupby: bool = False,
        summary: bool = False,
        cum_value: dict[str, Any] | None = None,
        cum_price: dict[str, Any] | None = None,
        prices: dict[str, Any] | None = None,
        tempo: dict[str, TempoLabels] | None = None,
    ) -> list[Row]:
        """Compute the rows (see :meth:`get_data_analytics`)."""
        cum_value = cum_value or {}
        cum_price = cum_price or {}
        # Work on copies: an instance can be analysed several times.
        rows = [dict(row) for row in self._rows]
        columns = list(self._columns)
        if not rows:
            return []

        rows, step_hour = self._prepare_rows(rows, columns, start_date)
        if not rows:
            return []

        weights = self._apply_value_conversion(rows, columns, convertKwh, step_hour)

        if intervals:
            self._set_offpeak(rows, intervals)

        if groupby:
            rows, columns = self._groupby_period(rows, step_hour)

        # Length of each row in hours, to prorate the monthly subscription.
        period_hours: list[float | int]
        if not step_hour:
            period_hours = [24] * len(rows)
        elif groupby:
            period_hours = [1] * len(rows)
        else:
            period_hours = weights

        if tempo:
            self._set_tempo_days(rows, columns, tempo)

        notes = list(dict.fromkeys(row["notes"] for row in rows))
        self._apply_pricing(
            rows, columns, prices, tempo, summary, cum_price, notes, period_hours
        )

        if summary:
            self._apply_value_summary(rows, columns, cum_value, notes)

        return [{column: row.get(column, NAN) for column in columns} for row in rows]

    # ------------------------------------------------------------------ #
    # Dates
    # ------------------------------------------------------------------ #
    def _localize(self, naive: dt, is_dst: bool) -> dt:
        """Attach the local timezone like ``tz_localize``.

        ``is_dst`` picks the summer-time pass of an ambiguous (fall-back)
        time; a nonexistent (spring-forward) time is shifted forward to the
        end of the gap (``nonexistent="shift_forward"``).
        """
        tz = self.local_timezone
        aware = naive.replace(tzinfo=tz, fold=0 if is_dst else 1)
        if aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None) == naive:
            return aware
        # In the gap: the offset changes between these two UTC instants.
        before = naive.replace(tzinfo=tz, fold=0).utcoffset()
        after = naive.replace(tzinfo=tz, fold=1).utcoffset()
        assert before is not None and after is not None
        low = (naive - max(before, after)).replace(tzinfo=UTC)
        high = (naive - min(before, after)).replace(tzinfo=UTC)
        target = high.astimezone(tz).utcoffset()
        while high - low > timedelta(seconds=1):
            middle = low + (high - low) / 2
            if middle.astimezone(tz).utcoffset() == target:
                high = middle
            else:
                low = middle
        return high.replace(microsecond=0).astimezone(tz)

    def _parse_dates(self, values: list[Any]) -> list[dt]:
        """Parse dates, all with the same format (with time, else date only)."""
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return [
                    value if isinstance(value, dt) else dt.strptime(value, fmt)
                    for value in values
                ]
            except (TypeError, ValueError):
                continue
        raise ValueError(f"Unexpected date format in {values[:3]}")

    def _prepare_rows(
        self, rows: list[Row], columns: list[str], start_date: dt | None
    ) -> tuple[list[Row], bool]:
        """Localize dates, filter on ``start_date`` and mark every row standard.

        Returns the rows and whether the data is stepped (has an
        ``interval_length`` column).
        """
        # On the DST fall-back day the same local hour appears twice: the first
        # occurrence is still summer time (DST), the repeated one is winter time.
        seen: set[dt] = set()
        for row, date in zip(
            rows, self._parse_dates([r["date"] for r in rows]), strict=True
        ):
            if date.tzinfo is not None:
                row["date"] = date.astimezone(self.local_timezone)
                continue
            row["date"] = self._localize(date, date not in seen)
            seen.add(date)

        step_hour = "interval_length" in columns

        if start_date:
            # start_date is inclusive, like the API range it was requested
            # with: a daily reading is dated at 00:00 of its own day and a
            # detail reading at the start of its interval, so the reading
            # sitting exactly on start_date is the first one asked for and
            # must be kept.
            if isinstance(start_date, str):
                start_date = dt.fromisoformat(start_date)
            if start_date.tzinfo is None:
                start_date = self._localize(start_date, True)
            # Compare instants: same-zone datetimes compare their wall clock
            # and would mix up the two passes of the DST fall-back hour.
            threshold = start_date.timestamp()
            rows = [row for row in rows if row["date"].timestamp() >= threshold]

        if "notes" not in columns:
            columns.append("notes")
        for row in rows:
            row["notes"] = ATTR_STANDARD
        return rows, step_hour

    # ------------------------------------------------------------------ #
    # Values
    # ------------------------------------------------------------------ #
    def _apply_value_conversion(
        self, rows: list[Row], columns: list[str], convertKwh: bool, step_hour: bool
    ) -> list[float | int]:
        """Weight values by interval length and optionally convert Wh to kWh.

        Returns the weight (interval length in hours) of each row.
        """
        weights: list[float | int]
        if step_hour:
            weights = [self._weighted_interval(row["interval_length"]) for row in rows]
            if any(isinstance(weight, float) for weight in weights):
                weights = [float(weight) for weight in weights]
        else:
            weights = [1] * len(rows)
        if "interval_length" not in columns:
            columns.append("interval_length")

        values = _to_numeric([row["value"] for row in rows])
        for row, value, weight in zip(rows, values, weights, strict=True):
            row["interval_length"] = weight
            row["value"] = value / 1000 * weight if convertKwh else value * weight
        return weights

    def _groupby_period(
        self, rows: list[Row], step_hour: bool
    ) -> tuple[list[Row], list[str]]:
        """Aggregate values by note and period (hour or local day)."""
        tz = self.local_timezone
        # Keyed on the UTC instant: same-zone datetimes compare their wall
        # clock, which would merge the two passes of the DST fall-back hour.
        groups: dict[tuple[str, dt], tuple[dt, list[Any]]] = {}
        for row in rows:
            date: dt = row["date"]
            if step_hour:
                period = (
                    date.astimezone(UTC)
                    .replace(minute=0, second=0, microsecond=0)
                    .astimezone(tz)
                )
            else:
                period = self._localize(dt.combine(date.date(), time()), True)
            key = (row["notes"], period.astimezone(UTC))
            groups.setdefault(key, (period, []))[1].append(row["value"])

        grouped: list[Row] = []
        for (note, _), (period, values) in sorted(
            groups.items(), key=lambda item: item[0]
        ):
            if any(isinstance(value, float) for value in values):
                total: float | int = _float_sum(float(value) for value in values)
            else:
                total = sum(values)
            grouped.append({"notes": note, "date": period, "value": total})
        return grouped, ["notes", "date", "value"]

    # ------------------------------------------------------------------ #
    # Off-peak, Tempo, prices and sums
    # ------------------------------------------------------------------ #
    def _set_offpeak(self, rows: list[Row], intervals: list[tuple[str, str]]) -> None:
        """Mark the rows starting in an off-peak interval.

        ``date`` holds the START of each reading's interval (see
        _shift_timestamps_to_interval_start), so bounds are start-inclusive /
        end-exclusive: a reading starting at ``end`` already belongs to the
        next (non-offpeak) slot. Ranges may span midnight (22:00 -> 06:00).
        """
        for interval in intervals:
            start, end = _parse_time(interval[0]), _parse_time(interval[1])
            for row in rows:
                wall = row["date"].time()
                if (
                    (start <= wall < end)
                    if start <= end
                    else (wall >= start or wall < end)
                ):
                    row["notes"] = ATTR_OFFPEAK

    @staticmethod
    def _set_tempo_days(
        rows: list[Row], columns: list[str], tempo: dict[str, TempoLabels]
    ) -> None:
        """Add the Tempo colour of each row's local day (``NaN`` when unknown)."""
        if "tempo" not in columns:
            columns.append("tempo")
        for row in rows:
            row["tempo"] = tempo.get(row["date"].date().isoformat(), NAN)

    @staticmethod
    def _apply_pricing(
        rows: list[Row],
        columns: list[str],
        prices: dict[str, Any] | None,
        tempo: dict[str, TempoLabels] | None,
        summary: bool,
        cum_price: dict[str, Any],
        notes: list[str],
        period_hours: list[float | int],
    ) -> None:
        """Compute a price per row and, if requested, a cumulative price per note.

        ``prices["subscription"]`` (monthly fee) is prorated to each row by its
        length (``period_hours``) over the days of the row's month, then added
        to the row price and reported in the ``subscription`` column.
        """
        if not prices:
            return

        # pandas sets the column type when the column is created, even if no
        # row matches: None makes an object column (None kept, NaN elsewhere),
        # a number a float column where a later None becomes NaN.
        object_column = False

        def set_price(
            mode: str, unit_price: float | None, colour: str | None = None
        ) -> None:
            nonlocal object_column
            if "price" not in columns:
                columns.append("price")
                object_column = unit_price is None
                for row in rows:
                    row["price"] = NAN
            for row in rows:
                if row["notes"] != mode or (
                    colour is not None and row.get("tempo") != colour
                ):
                    continue
                if unit_price is not None:
                    price = row["value"] * unit_price
                    row["price"] = price if object_column else float(price)
                else:
                    row["price"] = None if object_column else NAN

        for mode, values in prices.items():
            if not isinstance(values, dict):
                continue
            for offset, price in values.items():
                if tempo and offset in TEMPO_DAYS:
                    set_price(mode, price, offset)
                elif offset == "price":
                    set_price(mode, price)
                else:
                    set_price(mode, None)

        if subscription := prices.get("subscription"):
            columns.append("subscription")
            for row, hours in zip(rows, period_hours, strict=True):
                date: dt = row["date"]
                month_hours = monthrange(date.year, date.month)[1] * 24
                row["subscription"] = subscription * hours / month_hours
                # None (no price) counts as NaN, as in pandas.
                price = NAN if row["price"] is None else row["price"]
                row["price"] = price + row["subscription"]

        if summary:
            columns.append("sum_price")
            for note in notes:
                selected = [row for row in rows if row["notes"] == note]
                sums = _cumsum([row.get("price", NAN) for row in selected])
                offset_price = cum_price.get(note, 0)
                for row, total in zip(selected, sums, strict=True):
                    # A new pandas column filled with NaN first: always floats.
                    row["sum_price"] = float(total + offset_price)

    @staticmethod
    def _apply_value_summary(
        rows: list[Row], columns: list[str], cum_value: dict[str, Any], notes: list[str]
    ) -> None:
        """Add a cumulative value sum per note."""
        columns.append("sum_value")
        for note in notes:
            selected = [row for row in rows if row["notes"] == note]
            sums = _cumsum([row["value"] for row in selected])
            offset_value = cum_value.get(note, 0)
            for row, total in zip(selected, sums, strict=True):
                row["sum_value"] = float(total + offset_value)

    def _weighted_interval(self, interval: str) -> float | int:
        """Interval length in hours (``PT30M`` -> 0.5), 1 when unknown."""
        if interval and len(rslt := re.findall("PT([0-9]{1,2})M", interval)) == 1:
            return int(rslt[0]) / 60
        return 1

    def _parse_iso8601_duration_to_minutes(self, duration: str) -> int:
        """Parse ISO 8601 duration format to minutes."""
        match = re.match(r"PT(\d+)([HM])", duration)
        if not match:
            return 30

        value = int(match.group(1))
        unit = match.group(2)

        return value * 60 if unit == "H" else value

    def _shift_timestamps_to_interval_start(
        self, readings: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """
        Shift timestamps from interval END to interval START.

        Enedis API returns timestamps representing the END of each measurement interval.
        For better UX and to avoid confusion with midnight timestamps, we shift all timestamps
        backwards by the interval_length to represent the START of each interval.

        Example with 30min intervals:
            API returns:  2025-11-22 00:30:00 (end of 00:00-00:30 interval)
            We transform: 2025-11-22 00:00:00 (start of 00:00-00:30 interval)

        This also fixes the midnight edge case where:
            API returns:  2025-11-23 00:00:00 (end of 23:30-00:00 interval of day 22)
            We transform: 2025-11-22 23:30:00 (start of that interval, correctly on day 22)

        Readings without an interval_length (e.g. daily aggregates) are returned
        unchanged. Input readings are never mutated: callers (e.g. EnedisByPDL.stats,
        a property recomputed on every access from the same stored list) may reuse
        them across multiple EnedisAnalytics calls.
        """
        shifted_count = 0
        shifted_readings: list[dict[str, Any]] = []
        seen_dates: set[dt] = set()

        for reading in readings:
            interval_length_iso = reading.get("interval_length")
            original_date = reading.get("date")
            if not original_date or not interval_length_iso:
                shifted_readings.append(reading)
                continue

            # Parse ISO 8601 duration to minutes
            interval_minutes = self._parse_iso8601_duration_to_minutes(
                interval_length_iso
            )

            # Parse datetime (handle both formats: "YYYY-MM-DD HH:MM:SS" and "YYYY-MM-DDTHH:MM:SS")
            try:
                if "T" in original_date:
                    dt_orig_date = dt.fromisoformat(original_date)
                else:
                    dt_orig_date = dt.strptime(
                        original_date, "%Y-%m-%d %H:%M:%S"
                    ).replace(tzinfo=self.local_timezone)

                # On the DST fall-back day the same wall-clock time appears
                # twice: the repeated one is the second (winter time) pass.
                if dt_orig_date.tzinfo is not None:
                    if dt_orig_date in seen_dates:
                        dt_orig_date = dt_orig_date.replace(fold=1)
                    seen_dates.add(dt_orig_date)

                # Shift backwards by interval_length, in absolute time so the
                # DST transition is accounted for
                delta = timedelta(minutes=interval_minutes)
                if dt_orig_date.tzinfo is not None:
                    shifted_dt = (dt_orig_date.astimezone(UTC) - delta).astimezone(
                        dt_orig_date.tzinfo
                    )
                else:
                    shifted_dt = dt_orig_date - delta

                # Format back to original format
                new_date = (
                    shifted_dt.strftime("%Y-%m-%dT%H:%M:%S")
                    if "T" in original_date
                    else shifted_dt.strftime("%Y-%m-%d %H:%M:%S")
                )

                shifted_readings.append({**reading, "date": new_date})
                shifted_count += 1

            except ValueError as e:
                logger.warning(
                    f"[ENEDIS] Failed to shift timestamp '{original_date}': {e}"
                )
                shifted_readings.append(reading)

        if shifted_count > 0:
            logger.info(
                f"[ENEDIS] Shifted {shifted_count} timestamps from interval END → START"
            )

        return shifted_readings
