"""Offer comparison and self-consumption simulation (pure Python, no pandas).

Conventions
-----------
* Energy of a reading:

  - load curve reading (``interval_length`` such as ``"PT30M"``): ``value``
    is the average power in W over the interval, so the energy is
    ``W * hours / 1000`` kWh;
  - daily reading (no ``interval_length``): ``value`` is in Wh, the energy is
    ``Wh / 1000`` kWh.

* Load curve ``date`` is the START of the interval, as served by the v2
  gateway (00:00 covers 00:00-00:30). Off-peak intervals are matched on that
  start time, start-inclusive / end-exclusive, and may span midnight
  (``("22:00:00", "06:00:00")``).
* Tempo: the colour of a reading is the colour of its calendar date (the
  same convention as :mod:`myelectricaldatapy.analytics`, although the real
  Tempo day runs from 06:00 to 06:00). Tempo off-peak hours are the regulated
  22:00-06:00, whatever the contract off-peak hours. A TEMPO offer is skipped
  when a day of the readings has no colour in the mapping.
* Subscription: the monthly price is pro-rated per calendar month, each
  covered day counting ``1 / days_in_month`` month (a full month counts
  exactly 1), unless ``months`` is given.
* All amounts are EUR TTC.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime as dt, time, tzinfo as _tzinfo
import logging
import re
from typing import TYPE_CHECKING

from pydantic import BaseModel

from .exceptions import AnalyticsError
from .formats import offpeak_hours_text
from .types import (
    DataCollect,
    EnergyOffer,
    IntervalReading,
    StandardPrice,
    TempoMapping,
    TempoPrice,
)
from .tz import get_local_timezone

if TYPE_CHECKING:
    from .api import Enedis

logger = logging.getLogger(__name__)

TEMPO_OFFPEAK_INTERVALS: list[tuple[str, str]] = [("22:00:00", "06:00:00")]
"""Regulated off-peak hours of the Tempo offers."""

_DURATION = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?$", re.IGNORECASE)
_HOUR = re.compile(r"^\s*(\d{1,2})\s*[hH:](\d{2})(?::(\d{2}))?\s*$")
_RANGE = re.compile(r"(\d{1,2}[hH:]\d{2})\s*-\s*(\d{1,2}[hH:]\d{2})")
_POWER = re.compile(r"(\d+)")


class OfferCost(BaseModel):
    """Simulated cost of an offer over the readings (EUR TTC).

    kwh: total energy priced; kwh_offpeak: part priced at off-peak prices
    (0 for BASE offers); months: subscription months charged.
    """

    offer: EnergyOffer
    energy_cost: float
    subscription_cost: float
    total: float
    kwh: float
    kwh_offpeak: float
    months: float


class SelfConsumption(BaseModel):
    """Self-consumption balance of a production installation (kWh).

    consumption_kwh and production_kwh are the totals of each load curve;
    self_consumed_kwh, surplus_kwh and grid_import_kwh only count the
    intervals present in both load curves.
    """

    consumption_kwh: float
    production_kwh: float
    self_consumed_kwh: float
    surplus_kwh: float
    grid_import_kwh: float
    self_consumption_rate: float | None
    self_sufficiency_rate: float | None


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _interval_hours(interval_length: str) -> float:
    """``"PT30M"`` -> 0.5, ``"PT1H"`` -> 1.0."""
    match = _DURATION.match(interval_length.strip())
    if not match or not any(match.groups()):
        raise AnalyticsError(f"Unsupported interval length {interval_length!r}")
    hours, minutes = match.groups()
    return int(hours or 0) + int(minutes or 0) / 60


def _parse_time(value: str) -> time:
    """``"22:00:00"``, ``"22:00"``, ``"22H00"`` or ``"6h30"`` -> :class:`time`."""
    match = _HOUR.match(value)
    if not match:
        raise ValueError(f"Unsupported off-peak hour {value!r}")
    hour, minute, second = (int(part or 0) for part in match.groups())
    if hour == 24 and minute == 0 and second == 0:
        hour = 0
    return time(hour, minute, second)


def parse_offpeak_hours(text: str | None) -> list[tuple[str, str]]:
    """Contract off-peak hours -> ``[("22:00:00", "06:00:00"), ...]``.

    Accepts the Enedis contract format (``"HC (22H00-06H00;12H00-14H00)"``)
    and the other forms understood by
    :func:`~myelectricaldatapy.formats.offpeak_hours_text`.
    """
    normalized = offpeak_hours_text(text) if text else None
    if not normalized:
        return []
    return [
        (_parse_time(start).isoformat(), _parse_time(end).isoformat())
        for start, end in _RANGE.findall(normalized)
    ]


def _normalize_intervals(
    intervals: Iterable[tuple[str, str]] | None,
) -> list[tuple[time, time]]:
    return [(_parse_time(start), _parse_time(end)) for start, end in intervals or []]


def _is_offpeak(moment: time, intervals: list[tuple[time, time]]) -> bool:
    """Start-inclusive / end-exclusive, ranges may span midnight."""
    for start, end in intervals:
        if start <= end:
            if start <= moment < end:
                return True
        elif moment >= start or moment < end:
            return True
    return False


class _Reading:
    """A reading converted to kWh at a local wall-clock start time."""

    __slots__ = ("kwh", "start", "stepped")

    def __init__(self, start: dt, kwh: float, stepped: bool) -> None:
        self.start = start
        self.kwh = kwh
        self.stepped = stepped


def _parse_date(value: str, timezone: _tzinfo) -> dt:
    parsed = dt.fromisoformat(value.strip())
    if parsed.tzinfo is not None:
        # Aware timestamps are converted to local wall-clock time.
        parsed = parsed.astimezone(timezone).replace(tzinfo=None)
    return parsed


def _convert(reading: IntervalReading, timezone: _tzinfo) -> _Reading:
    try:
        value = float(reading.value)
        start = _parse_date(reading.date, timezone)
    except ValueError as error:
        raise AnalyticsError(f"Invalid reading {reading!r}: {error}") from error
    if reading.interval_length:
        return _Reading(
            start, value * _interval_hours(reading.interval_length) / 1000, True
        )
    return _Reading(start, value / 1000, False)


def _readings(data: DataCollect, timezone: _tzinfo | None) -> list[_Reading]:
    zone = timezone or get_local_timezone()
    return [_convert(item, zone) for item in data.meter_reading.interval_reading]


def _covered_months(days: Iterable[date]) -> float:
    """Each distinct day counts ``1 / days_in_month`` month."""
    return sum(1 / calendar.monthrange(day.year, day.month)[1] for day in set(days))


def _energy_cost(
    offer: EnergyOffer,
    readings: list[_Reading],
    offpeak: list[tuple[time, time]],
    tempo: TempoMapping | None,
) -> tuple[float, float] | None:
    """Return ``(energy_cost, kwh_offpeak)`` or None when it cannot be priced."""
    prices = offer.to_prices()
    if prices is None:
        logger.debug("Offer %s (%s) not supported", offer.id, offer.offer_type)
        return None
    standard, offpeak_price = prices.standard, prices.offpeak

    if offpeak_price is None:
        if not isinstance(standard, StandardPrice):
            return None
        return sum(item.kwh for item in readings) * standard.price, 0.0

    if not all(item.stepped for item in readings):
        logger.debug(
            "Offer %s (%s) needs a load curve, skipped", offer.id, offer.offer_type
        )
        return None

    if isinstance(standard, TempoPrice) and isinstance(offpeak_price, TempoPrice):
        if not tempo:
            logger.debug("Offer %s (TEMPO) needs the tempo colours, skipped", offer.id)
            return None
        tempo_offpeak = _normalize_intervals(TEMPO_OFFPEAK_INTERVALS)
        cost = kwh_offpeak = 0.0
        for item in readings:
            colour = tempo.get(item.start.date().isoformat())
            if colour is None:
                logger.debug(
                    "Offer %s (TEMPO) skipped: no tempo colour for %s",
                    offer.id,
                    item.start.date(),
                )
                return None
            if _is_offpeak(item.start.time(), tempo_offpeak):
                cost += item.kwh * getattr(offpeak_price, colour)
                kwh_offpeak += item.kwh
            else:
                cost += item.kwh * getattr(standard, colour)
        return cost, kwh_offpeak

    if isinstance(standard, StandardPrice) and isinstance(offpeak_price, StandardPrice):
        if not offpeak:
            logger.debug(
                "Offer %s (%s) needs off-peak hours, skipped",
                offer.id,
                offer.offer_type,
            )
            return None
        cost = kwh_offpeak = 0.0
        for item in readings:
            if _is_offpeak(item.start.time(), offpeak):
                cost += item.kwh * offpeak_price.price
                kwh_offpeak += item.kwh
            else:
                cost += item.kwh * standard.price
        return cost, kwh_offpeak

    return None


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def compare_offers(
    readings: DataCollect,
    offers: Iterable[EnergyOffer],
    offpeak_intervals: list[tuple[str, str]] | None = None,
    tempo: TempoMapping | None = None,
    months: float | None = None,
    timezone: _tzinfo | None = None,
) -> list[OfferCost]:
    """Simulate the cost of each offer over ``readings``, cheapest first.

    readings: consumption load curve or daily consumption. Daily data can
        only price BASE offers.
    offers: catalogue offers; only BASE, HC_HP and TEMPO are supported, other
        types and offers that cannot be priced from the data (HC_HP without
        load curve or off-peak intervals, TEMPO without load curve or with a
        day missing in ``tempo``) are skipped (logged at debug level).
    offpeak_intervals: off-peak hours of HC_HP offers, as ``"HH:MM:SS"``
        or Enedis ``"22H00"`` style bounds.
    tempo: Tempo colour per calendar date (``YYYY-MM-DD``).
    months: subscription months to charge; defaults to the covered period
        pro-rated per calendar month.
    timezone: zone in which aware timestamps are read (local by default);
        naive timestamps are local wall-clock time.
    """
    items = _readings(readings, timezone)
    offpeak = _normalize_intervals(offpeak_intervals)
    if months is None:
        months = _covered_months(item.start.date() for item in items)
    kwh = sum(item.kwh for item in items)

    results: list[OfferCost] = []
    for offer in offers:
        priced = _energy_cost(offer, items, offpeak, tempo)
        if priced is None:
            continue
        energy_cost, kwh_offpeak = priced
        subscription_cost = (offer.subscription_price or 0.0) * months
        results.append(
            OfferCost(
                offer=offer,
                energy_cost=energy_cost,
                subscription_cost=subscription_cost,
                total=energy_cost + subscription_cost,
                kwh=kwh,
                kwh_offpeak=kwh_offpeak,
                months=months,
            )
        )
    return sorted(results, key=lambda item: item.total)


def _power_kva(subscribed_power: str | None) -> int | None:
    """``"9 kVA"`` -> 9."""
    if subscribed_power and (match := _POWER.search(subscribed_power)):
        return int(match.group(1))
    return None


async def async_compare_offers(
    api: Enedis,
    pdl: str,
    start: dt,
    end: dt,
    power_kva: int | None = None,
    offer_types: Iterable[str] | None = None,
    provider: str | None = None,
) -> list[OfferCost]:
    """Fetch the PDL data and the catalogue, then :func:`compare_offers`.

    The subscribed power (unless ``power_kva`` is given) and the off-peak
    hours come from the contract. The consumption load curve is used, or the
    daily consumption when it is unavailable (only BASE offers can then be
    priced). The Tempo calendar is fetched only when a TEMPO offer is
    compared.
    """
    contract = await api.async_get_contract(pdl)
    if power_kva is None and contract is not None:
        power_kva = _power_kva(contract.subscribed_power)
    offpeak = parse_offpeak_hours(contract.offpeak_hours if contract else None)

    readings = await api.async_get_details_consumption(pdl, start, end)
    if readings is None:
        logger.debug("No load curve for %s, using the daily consumption", pdl)
        readings = await api.async_get_daily_consumption(pdl, start, end)

    types = {kind.upper() for kind in offer_types} if offer_types else None
    offers = [
        offer
        for offer in await api.async_get_offers(provider=provider, power_kva=power_kva)
        if types is None or offer.offer_type in types
    ]

    tempo: TempoMapping | None = None
    if any(offer.offer_type == "TEMPO" for offer in offers):
        tempo = await api.async_get_tempo(start, end)

    return compare_offers(readings, offers, offpeak_intervals=offpeak, tempo=tempo)


def self_consumption(
    consumption: DataCollect,
    production: DataCollect,
    timezone: _tzinfo | None = None,
) -> SelfConsumption:
    """Self-consumption balance from the consumption and production load curves.

    Readings are aligned on their timestamp; only the intervals present in
    both curves count in the self-consumed, surplus and grid import energies.
    Per interval: self-consumed = min(c, p), surplus = max(p - c, 0),
    import = max(c - p, 0).

    Raises AnalyticsError when given daily data.
    """
    series: list[dict[dt, float]] = []
    for name, data in (("consumption", consumption), ("production", production)):
        items = _readings(data, timezone)
        if not all(item.stepped for item in items):
            raise AnalyticsError(f"Self-consumption needs a {name} load curve")
        values: dict[dt, float] = defaultdict(float)
        for item in items:
            values[item.start] += item.kwh
        series.append(values)
    cons, prod = series

    self_consumed = surplus = grid_import = 0.0
    for moment in cons.keys() & prod.keys():
        c, p = cons[moment], prod[moment]
        self_consumed += min(c, p)
        surplus += max(p - c, 0.0)
        grid_import += max(c - p, 0.0)

    consumption_kwh = sum(cons.values())
    production_kwh = sum(prod.values())
    return SelfConsumption(
        consumption_kwh=consumption_kwh,
        production_kwh=production_kwh,
        self_consumed_kwh=self_consumed,
        surplus_kwh=surplus,
        grid_import_kwh=grid_import,
        self_consumption_rate=self_consumed / production_kwh
        if production_kwh
        else None,
        self_sufficiency_rate=self_consumed / consumption_kwh
        if consumption_kwh
        else None,
    )


__all__ = [
    "TEMPO_OFFPEAK_INTERVALS",
    "OfferCost",
    "SelfConsumption",
    "async_compare_offers",
    "compare_offers",
    "parse_offpeak_hours",
    "self_consumption",
]
