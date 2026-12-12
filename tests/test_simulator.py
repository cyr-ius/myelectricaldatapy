"""Tests of the offer comparison and self-consumption simulator."""

from __future__ import annotations

from datetime import datetime as dt, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from myelectricaldatapy import simulator
from myelectricaldatapy.exceptions import AnalyticsError
from myelectricaldatapy.simulator import (
    OfferCost,
    async_compare_offers,
    compare_offers,
    parse_offpeak_hours,
    self_consumption,
)
from myelectricaldatapy.types import Contract, DataCollect, EnergyOffer

BASE = EnergyOffer(
    id="base", offer_type="BASE", power_kva=9, subscription_price=10, base_price=0.2
)
HCHP = EnergyOffer(
    id="hchp",
    offer_type="HC_HP",
    power_kva=9,
    subscription_price=12,
    hp_price=0.25,
    hc_price=0.1,
)
TEMPO = EnergyOffer(
    id="tempo",
    offer_type="TEMPO",
    power_kva=9,
    subscription_price=11,
    tempo_blue_hc=0.1,
    tempo_blue_hp=0.12,
    tempo_white_hc=0.14,
    tempo_white_hp=0.16,
    tempo_red_hc=0.15,
    tempo_red_hp=0.7,
)
WEEKEND = EnergyOffer(
    id="weekend", offer_type="BASE_WEEKEND", subscription_price=1, base_price=0.01
)


def load_curve(
    start: str, watts: list[float], step: str = "PT30M", minutes: int = 30
) -> DataCollect:
    """Build a load curve from ``start`` (interval starts)."""
    first = dt.fromisoformat(start)
    return DataCollect.model_validate(
        {
            "meter_reading": {
                "interval_reading": [
                    {
                        "value": str(value),
                        "date": (first + timedelta(minutes=minutes * i)).strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                        "interval_length": step,
                        "measure_type": "B",
                    }
                    for i, value in enumerate(watts)
                ]
            }
        }
    )


def daily(values: dict[str, float]) -> DataCollect:
    return DataCollect.model_validate(
        {
            "meter_reading": {
                "interval_reading": [
                    {"value": str(value), "date": day} for day, value in values.items()
                ]
            }
        }
    )


def by_id(results: list[OfferCost]) -> dict[str, OfferCost]:
    return {item.offer.id: item for item in results}


def test_base_vs_hchp_ranking_night_consumption() -> None:
    """Consumption at night favours HC/HP; energy in kWh = W * h / 1000."""
    # 2000 W from 22:00 to 02:00 (8 half-hours) -> 8 kWh, all off-peak.
    data = load_curve("2024-01-01 22:00:00", [2000] * 8)
    results = compare_offers(
        data, [BASE, HCHP], offpeak_intervals=[("22:00:00", "06:00:00")], months=0
    )
    assert [item.offer.id for item in results] == ["hchp", "base"]
    costs = by_id(results)
    assert costs["base"].kwh == pytest.approx(8)
    assert costs["base"].energy_cost == pytest.approx(1.6)
    assert costs["hchp"].kwh_offpeak == pytest.approx(8)
    assert costs["hchp"].energy_cost == pytest.approx(0.8)
    assert costs["hchp"].total == pytest.approx(0.8)


def test_day_consumption_favours_base() -> None:
    data = load_curve("2024-01-01 10:00:00", [2000] * 4)
    results = compare_offers(
        data, [HCHP, BASE], offpeak_intervals=[("22:00:00", "06:00:00")], months=0
    )
    assert [item.offer.id for item in results] == ["base", "hchp"]
    assert results[1].kwh_offpeak == 0


def test_offpeak_bounds_and_enedis_format() -> None:
    """Start-inclusive / end-exclusive on the interval start, "22H00" accepted."""
    # 21:30, 22:00 ... 05:30, 06:00: 1 kWh each half-hour.
    data = load_curve("2024-01-01 21:30:00", [2000] * 18)
    (cost,) = compare_offers(data, [HCHP], offpeak_intervals=[("22H00", "06H00")])
    # 22:00 -> 05:30 included: 16 half-hours, 21:30 and 06:00 are peak.
    assert cost.kwh == pytest.approx(18)
    assert cost.kwh_offpeak == pytest.approx(16)


def test_parse_offpeak_hours() -> None:
    assert parse_offpeak_hours("HC (22H00-06H00)") == [("22:00:00", "06:00:00")]
    assert parse_offpeak_hours("HC (1H30-7H30;12H00-14H00)") == [
        ("01:30:00", "07:30:00"),
        ("12:00:00", "14:00:00"),
    ]
    assert parse_offpeak_hours(None) == []


def test_unsupported_and_missing_data_skipped() -> None:
    data = load_curve("2024-01-01 10:00:00", [1000] * 2)
    results = compare_offers(data, [BASE, HCHP, WEEKEND, TEMPO])
    # No off-peak intervals, no tempo colours, weekend type not supported.
    assert [item.offer.id for item in results] == ["base"]


def test_tempo_by_colour() -> None:
    # 2024-01-01 blue, 2024-01-02 red: 05:30 (offpeak), 06:00 and 12:00 (peak).
    data = DataCollect.model_validate(
        {
            "meter_reading": {
                "interval_reading": [
                    {
                        "value": "2000",
                        "date": f"{day} {hour}",
                        "interval_length": "PT30M",
                    }
                    for day in ("2024-01-01", "2024-01-02")
                    for hour in ("05:30:00", "06:00:00", "12:00:00")
                ]
            }
        }
    )
    tempo = {"2024-01-01": "blue", "2024-01-02": "red"}
    (cost,) = compare_offers(data, [TEMPO], tempo=tempo, months=0)
    expected = 1 * 0.1 + 2 * 0.12 + 1 * 0.15 + 2 * 0.7
    assert cost.energy_cost == pytest.approx(expected)
    assert cost.kwh_offpeak == pytest.approx(2)


def test_tempo_missing_day_skips_offer() -> None:
    data = load_curve("2024-01-01 23:00:00", [1000] * 4)  # spans 2 dates
    assert compare_offers(data, [TEMPO], tempo={"2024-01-01": "white"}) == []


def test_daily_data_prices_only_base() -> None:
    data = daily({"2024-01-01": 10000, "2024-01-02": 5000})
    results = compare_offers(
        data,
        [BASE, HCHP, TEMPO],
        offpeak_intervals=[("22:00:00", "06:00:00")],
        tempo={"2024-01-01": "blue", "2024-01-02": "blue"},
    )
    assert [item.offer.id for item in results] == ["base"]
    assert results[0].kwh == pytest.approx(15)
    assert results[0].energy_cost == pytest.approx(3)


def test_subscription_prorated_per_calendar_month() -> None:
    # The whole of February 2024 (29 days) + 1 day of March (31 days).
    days = {f"2024-02-{day:02d}": 1000 for day in range(1, 30)}
    days["2024-03-01"] = 1000
    (cost,) = compare_offers(daily(days), [BASE])
    assert cost.months == pytest.approx(1 + 1 / 31)
    assert cost.subscription_cost == pytest.approx(10 * (1 + 1 / 31))
    assert cost.total == pytest.approx(cost.energy_cost + cost.subscription_cost)

    # A load curve counts each covered day once.
    curve = load_curve("2024-01-01 00:00:00", [100] * 96)  # 2 days
    (cost,) = compare_offers(curve, [BASE])
    assert cost.months == pytest.approx(2 / 31)

    (cost,) = compare_offers(curve, [BASE], months=3)
    assert cost.subscription_cost == pytest.approx(30)


def test_aware_timestamps_converted_to_timezone() -> None:
    from zoneinfo import ZoneInfo

    data = DataCollect.model_validate(
        {
            "meter_reading": {
                "interval_reading": [
                    # 21:00Z is 22:00 in Paris (winter): off-peak.
                    {
                        "value": "2000",
                        "date": "2024-01-01T21:00:00+00:00",
                        "interval_length": "PT30M",
                    }
                ]
            }
        }
    )
    (cost,) = compare_offers(
        data,
        [HCHP],
        offpeak_intervals=[("22:00", "06:00")],
        timezone=ZoneInfo("Europe/Paris"),
    )
    assert cost.kwh_offpeak == pytest.approx(1)


def _mock_api(details: DataCollect | None, offers: list[EnergyOffer]) -> Mock:
    api = Mock()
    api.async_get_contract = AsyncMock(
        return_value=Contract(
            subscribed_power="9 kVA", offpeak_hours="HC (22H00-06H00)"
        )
    )
    api.async_get_details_consumption = AsyncMock(return_value=details)
    api.async_get_daily_consumption = AsyncMock(
        return_value=daily({"2024-01-01": 8000})
    )
    api.async_get_offers = AsyncMock(return_value=offers)
    api.async_get_tempo = AsyncMock(return_value={"2024-01-01": "blue"})
    return api


START = dt(2024, 1, 1)
END = dt(2024, 1, 2)


async def test_async_compare_offers_load_curve() -> None:
    api = _mock_api(load_curve("2024-01-01 00:00:00", [2000] * 8), [BASE, HCHP, TEMPO])
    results = await async_compare_offers(api, "pdl", START, END, provider="EDF")

    api.async_get_offers.assert_awaited_once_with(provider="EDF", power_kva=9)
    api.async_get_tempo.assert_awaited_once_with(START, END)
    api.async_get_daily_consumption.assert_not_awaited()
    # 8 kWh between 00:00 and 04:00, all off-peak.
    assert [item.offer.id for item in results] == ["tempo", "hchp", "base"]
    assert by_id(results)["hchp"].kwh_offpeak == pytest.approx(8)


async def test_async_compare_offers_filters_and_daily_fallback() -> None:
    api = _mock_api(None, [BASE, HCHP, TEMPO])
    results = await async_compare_offers(
        api, "pdl", START, END, power_kva=6, offer_types=["base", "hc_hp"]
    )
    api.async_get_offers.assert_awaited_once_with(provider=None, power_kva=6)
    api.async_get_daily_consumption.assert_awaited_once_with("pdl", START, END)
    api.async_get_tempo.assert_not_awaited()  # no TEMPO offer compared
    assert [item.offer.id for item in results] == ["base"]
    assert results[0].kwh == pytest.approx(8)


def test_self_consumption() -> None:
    # 4 half-hours: consumption 1000 W, production 0/500/2000/3000 W.
    consumption = load_curve("2024-06-01 12:00:00", [1000] * 4)
    production = load_curve("2024-06-01 12:00:00", [0, 500, 2000, 3000])
    result = self_consumption(consumption, production)
    assert result.consumption_kwh == pytest.approx(2)
    assert result.production_kwh == pytest.approx(2.75)
    assert result.self_consumed_kwh == pytest.approx(0 + 0.25 + 0.5 + 0.5)
    assert result.surplus_kwh == pytest.approx(0.5 + 1)
    assert result.grid_import_kwh == pytest.approx(0.5 + 0.25)
    assert result.self_consumption_rate == pytest.approx(1.25 / 2.75)
    assert result.self_sufficiency_rate == pytest.approx(1.25 / 2)


def test_self_consumption_only_common_timestamps_and_no_production() -> None:
    consumption = load_curve("2024-06-01 12:00:00", [1000] * 4)
    production = load_curve("2024-06-01 13:00:00", [0] * 4)  # overlaps 2 slots
    result = self_consumption(consumption, production)
    assert result.grid_import_kwh == pytest.approx(1)
    assert result.self_consumed_kwh == 0
    assert result.self_consumption_rate is None
    assert result.self_sufficiency_rate == 0


def test_self_consumption_rejects_daily_data() -> None:
    curve = load_curve("2024-06-01 12:00:00", [1000])
    with pytest.raises(AnalyticsError):
        self_consumption(daily({"2024-06-01": 1000}), curve)
    with pytest.raises(AnalyticsError):
        self_consumption(curve, daily({"2024-06-01": 1000}))


def test_simulator_does_not_import_pandas() -> None:
    source = Path(simulator.__file__).read_text(encoding="utf-8")
    assert "import pandas" not in source
    assert "from pandas" not in source
