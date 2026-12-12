"""Tests analytics."""

from __future__ import annotations

from calendar import monthrange
from copy import deepcopy
from datetime import datetime as dt
import io
import subprocess
import sys
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from freezegun import freeze_time
import pytest

from myelectricaldatapy import (
    DAILY_CONSUM,
    DAILY_PROD,
    DETAIL_CONSUM,
    EnedisByPDL,
    EnergyOffer,
    LimitReached,
    Prices,
    Subscription,
)
from myelectricaldatapy.analytics import EnedisAnalytics
from myelectricaldatapy.types import DataCollect
from myelectricaldatapy.tz import LOCAL_TIMEZONE

from .consts import CLIENT_ID, CLIENT_SECRET, PDL

STANDARD_PRICE = {"standard": {"price": 0.17}}
OFFPEAK_INTERVALS = [("01:30:00", "08:00:00"), ("12:30:00", "14:00:00")]
HPHC_PRICE = {"standard": {"price": 0.17}, "offpeak": {"price": 0.18}}
CUMSUM_VALUE_0 = {"standard": {"sum_value": 0}, "offpeak": {"sum_value": 0}}
CUMSUM_PRICE_0 = {"standard": {"sum_price": 0}, "offpeak": {"sum_price": 0}}
CUMSUM_VALUE = {"standard": 100, "offpeak": 1000}
CUMSUM_PRICE = {"standard": 50, "offpeak": 75}
TEMPO_PRICE = {
    "standard": {"blue": 0.2, "white": 0.3, "red": 3},
    "offpeak": {"blue": 0.1, "white": 0.2, "red": 1.5},
}
START_D = dt.strptime("2023-03-01", "%Y-%m-%d").replace(tzinfo=LOCAL_TIMEZONE)
END_D = dt.strptime("2023-03-08", "%Y-%m-%d").replace(tzinfo=LOCAL_TIMEZONE)


@freeze_time("2023-03-01")
async def test_standard_daily_consumption(mock_enedis: Mock, session) -> None:
    """Test standard consumption."""
    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    api.set_data_fetch(DAILY_CONSUM)
    await api.async_update()
    resultat = api.stats["consumption"]

    assert resultat[0]["notes"] == "standard"
    assert resultat[0]["value"] == 42.045
    assert resultat[0].get("price") is None


@freeze_time("2023-03-01")
async def test_standard_daily_consumption_with_prices(
    mock_enedis: Mock, session
) -> None:
    """Test standard with price."""
    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    api.set_data_fetch(DAILY_CONSUM, prices=STANDARD_PRICE)
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]

    assert resultat[0]["notes"] == "standard"
    assert round(resultat[0]["price"], 2) == 7.15


@freeze_time("2023-03-01")
async def test_daily_consumption_with_subscription(mock_enedis: Mock, session) -> None:
    """The monthly subscription is prorated per day and added to the price."""
    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    api.set_data_fetch(DAILY_CONSUM, prices={**STANDARD_PRICE, "subscription": 31.0})
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]

    days = monthrange(resultat[0]["date"].year, resultat[0]["date"].month)[1]
    assert resultat[0]["subscription"] == pytest.approx(31.0 / days)
    assert resultat[0]["price"] == pytest.approx(
        resultat[0]["value"] * 0.17 + 31.0 / days
    )


@freeze_time("2023-03-01")
async def test_hphc_detail_consumption_with_subscription(
    mock_enedis: Mock, session
) -> None:
    """Hourly rows of both notes share the monthly subscription."""
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription="hphc",
    )
    api.set_data_fetch(
        DETAIL_CONSUM,
        prices={**HPHC_PRICE, "subscription": 24.0},
        intervals=OFFPEAK_INTERVALS,
    )
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]

    for row in resultat:
        fee = 24.0 / monthrange(row["date"].year, row["date"].month)[1] / 24
        rate = 0.17 if row["notes"] == "standard" else 0.18
        assert row["subscription"] == pytest.approx(fee)
        assert row["price"] == pytest.approx(row["value"] * rate + fee)


def test_subscription_must_be_positive() -> None:
    """A negative subscription is rejected."""
    with pytest.raises(ValueError):
        Prices.model_validate({**STANDARD_PRICE, "subscription": -1})


SELECTED_OFFER = EnergyOffer(
    id="103a8a96",
    name="Tarif Bleu",
    offer_type="HC_HP",
    power_kva=9,
    subscription_price=19.88,
    hc_price=0.1589,
    hp_price=0.2142,
)


@freeze_time("2023-03-01")
async def test_prices_from_selected_offer(mock_enedis: Mock, session) -> None:
    """Without prices, consumption is priced with the selected offer."""
    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    api.set_data_fetch(DAILY_CONSUM)
    with patch(
        "myelectricaldatapy.Enedis.async_get_selected_offer",
        return_value=SELECTED_OFFER,
    ):
        await api.async_update()
    resultat = api.stats["consumption"]

    assert api.offer is SELECTED_OFFER
    assert api.consum_prices.subscription == 19.88
    days = monthrange(resultat[0]["date"].year, resultat[0]["date"].month)[1]
    assert resultat[0]["price"] == pytest.approx(
        resultat[0]["value"] * 0.2142 + 19.88 / days
    )

    # Prices given to set_data_fetch take precedence over the offer, which
    # still gives the missing subscription.
    api.set_data_fetch(DAILY_CONSUM, prices=STANDARD_PRICE)
    assert api.consum_prices.standard.price == 0.17
    assert api.consum_prices.subscription == 19.88
    assert api.stats["consumption"][0]["subscription"] == pytest.approx(19.88 / days)

    # An explicit subscription wins, 0 counts none.
    api.set_data_fetch(DAILY_CONSUM, prices={**STANDARD_PRICE, "subscription": 0})
    assert api.consum_prices.subscription == 0
    assert "subscription" not in api.stats["consumption"][0]

    # The stored prices are not modified.
    assert api._params["consumption"]["prices"].subscription == 0


@freeze_time("2023-03-01")
async def test_standard_detail_consumption(mock_enedis: Mock, session) -> None:
    """Test standard with price."""
    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    api.set_data_fetch(DETAIL_CONSUM)
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]

    assert resultat[0]["notes"] == "standard"
    assert resultat[0].get("price") is None


@freeze_time("2023-03-01")
async def test_standard_detail_consumption_with_prices(
    mock_enedis: Mock, session
) -> None:
    """Test standard with price."""
    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    api.set_data_fetch(DETAIL_CONSUM, prices=STANDARD_PRICE)
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]

    assert resultat[0]["notes"] == "standard"
    assert round(resultat[0]["price"], 2) == 0.22


@freeze_time("2023-03-01")
async def test_hphc_detail_consumption(mock_enedis: Mock, session) -> None:
    # Without price
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription="hphc",
    )
    api.set_data_fetch(DETAIL_CONSUM, intervals=OFFPEAK_INTERVALS)
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]
    assert resultat[27]["value"] == 1.296
    assert resultat[28]["value"] == 0.618


@freeze_time("2023-03-01")
async def test_hphc_detail_consumption_with_prices(mock_enedis: Mock, session) -> None:
    """Test without offpeak , with price."""
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription="hphc",
    )
    api.set_data_fetch(DETAIL_CONSUM, prices=HPHC_PRICE, intervals=OFFPEAK_INTERVALS)
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]

    assert resultat[0]["notes"] == "offpeak"
    assert resultat[0]["value"] == 1.079
    assert resultat[0].get("sum_value") == 1.079
    assert round(resultat[2]["price"], 3) == 0.833


@freeze_time("2023-03-01")
async def test_hphc_daily_consumption(mock_enedis: Mock, session) -> None:
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription="hphc",
    )
    api.set_data_fetch(DAILY_CONSUM, intervals=OFFPEAK_INTERVALS)
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]

    assert resultat[0]["value"] == 42.045
    assert resultat[359]["value"] == 68.68


@freeze_time("2023-03-01")
async def test_hphc_daily_consumption_with_prices(mock_enedis: Mock, session) -> None:
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription="hphc",
    )
    api.set_data_fetch(DAILY_CONSUM, prices=HPHC_PRICE, intervals=OFFPEAK_INTERVALS)
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]

    assert resultat[0]["value"] == 42.045
    assert resultat[359]["value"] == 68.68


@freeze_time("2023-03-01")
async def test_hphc_check_summary_value(mock_enedis: Mock, session) -> None:
    """Test compare summary detail with summary daily.

    Summary of 01/03/2003 at 03/203/2023
    """

    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription="hphc",
    )
    api.set_data_fetch(
        DETAIL_CONSUM,
        prices=HPHC_PRICE,
        intervals=OFFPEAK_INTERVALS,
        cum_value=CUMSUM_VALUE_0,
        cum_price=CUMSUM_PRICE_0,
    )
    await api.async_update()
    resultat1 = api.stats["consumption"]

    sum_value = 0
    for rslt in resultat1:
        print(rslt)
        sum_value += rslt["value"]
        print(sum_value)
    sum_value_1 = resultat1[26]["sum_value"] + resultat1[77]["sum_value"]
    assert round(sum_value, 3) == round(sum_value_1, 3)

    api.set_data_fetch(
        DAILY_CONSUM,
        prices=HPHC_PRICE,
        intervals=OFFPEAK_INTERVALS,
        cum_value=CUMSUM_VALUE_0,
        cum_price=CUMSUM_PRICE_0,
    )
    await api.async_update(force_refresh=True)
    resultat2 = api.stats["consumption"]
    assert (
        round(sum_value, 3)
        == resultat2[358]["value"] + resultat2[359]["value"] + resultat2[360]["value"]
    )


@freeze_time("2023-03-01")
async def test_hphc_cumsums(mock_enedis: Mock, session) -> None:
    """Test cumulative summary."""
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription="hphc",
    )
    api.set_data_fetch(
        DETAIL_CONSUM,
        start=START_D,
        end=END_D,
        prices=HPHC_PRICE,
        intervals=OFFPEAK_INTERVALS,
        cum_value=CUMSUM_VALUE,
        cum_price=CUMSUM_PRICE,
    )
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]
    # offpeak
    assert resultat[0]["sum_value"] == resultat[0]["value"] + 1000
    assert resultat[0]["sum_price"] == resultat[0]["price"] + 75
    # standard
    assert resultat[27]["sum_value"] == resultat[27]["value"] + 100
    assert resultat[27]["sum_price"] == resultat[27]["price"] + 50


@freeze_time("2023-03-01")
async def test_hphc_cumsum_range(mock_enedis: Mock, session) -> None:  # pylint: disable=unused-argument
    """Test cumulative summary."""
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription="hphc",
    )
    api.set_data_fetch(
        DETAIL_CONSUM,
        start=START_D,
        end=END_D,
        prices=HPHC_PRICE,
        intervals=OFFPEAK_INTERVALS,
    )
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]
    # offpeak
    assert resultat[0]["sum_value"] is not None
    # standard
    assert resultat[27]["sum_value"] is not None

    api.set_data_fetch(
        DETAIL_CONSUM,
        start=dt.strptime("2023-03-01", "%Y-%m-%d").replace(tzinfo=LOCAL_TIMEZONE),
        end=dt.strptime("2023-03-28", "%Y-%m-%d").replace(tzinfo=LOCAL_TIMEZONE),
        prices=HPHC_PRICE,
        intervals=OFFPEAK_INTERVALS,
    )
    with patch(
        "myelectricaldatapy.Enedis.async_fetch_datas",
        side_effect=[mock_enedis, LimitReached(500, {"detail": "Limit reached"})],
    ):
        await api.async_refresh_collects()
        resultat = api.stats["consumption"]
        assert resultat[0]["sum_value"] is not None


@freeze_time("2023-3-1")
async def test_tempo_detail_comsumption(mock_enedis: Mock, session) -> None:
    """Test tempo pricings."""
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription=Subscription.TEMPO,
    )
    api.set_data_fetch(
        DETAIL_CONSUM,
        intervals=OFFPEAK_INTERVALS,
        cum_value=CUMSUM_VALUE,
        cum_price=CUMSUM_PRICE,
    )
    await api.async_update()
    resultat = api.stats["consumption"]

    assert resultat[0]["tempo"] == "blue"
    assert resultat[0]["value"] == 1.079
    assert resultat[0].get("sum_price") is None
    assert resultat[0]["sum_value"] == resultat[0]["value"] + 1000
    assert api.tempo == "blue"


@freeze_time("2023-3-1")
async def test_tempo_detail_comsumption_with_price(mock_enedis: Mock, session) -> None:
    """Test tempo pricings."""
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription=Subscription.TEMPO,
    )
    api.set_data_fetch(
        DETAIL_CONSUM,
        prices=TEMPO_PRICE,
        intervals=OFFPEAK_INTERVALS,
        cum_value=CUMSUM_VALUE,
        cum_price=CUMSUM_PRICE,
    )
    await api.async_update()
    resultat = api.stats["consumption"]

    assert resultat[0]["tempo"] == "blue"
    assert resultat[0]["value"] == 1.079
    assert resultat[0]["sum_price"] == resultat[0]["price"] + 75
    assert resultat[0]["sum_value"] == resultat[0]["value"] + 1000
    assert api.tempo == "blue"


@freeze_time("2023-3-1")
async def test_production(mock_enedis: Mock, session) -> None:
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription="tempo",
    )
    api.set_data_fetch(DAILY_PROD, intervals=OFFPEAK_INTERVALS)
    await api.async_refresh_collects()
    resultat = api.stats.get("production")
    assert resultat[0].get("tempo") is None
    assert resultat[0].get("price") is None
    assert resultat[1].get("value") == 32.464
    assert resultat[1].get("sum_value") == 74.509


@freeze_time("2023-3-1")
async def test_production_with_price(mock_enedis: Mock, session) -> None:
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription="tempo",
    )
    api.set_data_fetch(DAILY_PROD, prices=STANDARD_PRICE, intervals=OFFPEAK_INTERVALS)
    await api.async_refresh_collects()
    resultat = api.stats.get("production")
    assert round(resultat[1].get("price", 0), 3) == 5.519
    assert resultat[1].get("value") == 32.464
    assert resultat[1].get("sum_value") == 74.509
    assert round(resultat[1].get("sum_price", 0), 3) == 12.667


@pytest.mark.asyncio
async def test_start_date(mock_enedis: Mock, session) -> None:
    """Test with start_date."""
    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    api.set_data_fetch(
        DETAIL_CONSUM,
        start=dt.strptime("2023-3-7", "%Y-%m-%d").replace(tzinfo=LOCAL_TIMEZONE),
    )
    await api.async_refresh_collects()
    resultat = api.stats["consumption"]
    assert len(resultat) == 0


@freeze_time("2023-3-1")
async def test_twice_call(
    mock_enedis: Mock,  # pylint: disable=unused-argument
    session,
) -> None:
    """Tests raise exception."""
    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    api.set_data_fetch(DETAIL_CONSUM, intervals=OFFPEAK_INTERVALS)
    api.set_data_fetch(DAILY_PROD)
    await api.async_update()
    assert len(api.stats["consumption"]) != 0
    assert len(api.stats["production"]) != 0
    assert api.stats["consumption"][0]["notes"] == "offpeak"
    assert api.stats["production"][0]["notes"] == "standard"
    await api.async_update()
    assert api.last_access is not None


# --- EnedisAnalytics internals: interval-start timestamp shift ---------------


def test_shift_timestamps_basic() -> None:
    """A 30min reading is shifted back from interval END to interval START."""
    analytics = EnedisAnalytics([], timezone=LOCAL_TIMEZONE)
    readings = [
        {"date": "2023-03-01 00:30:00", "value": "100", "interval_length": "PT30M"}
    ]

    shifted = analytics._shift_timestamps_to_interval_start(readings)

    assert shifted[0]["date"] == "2023-03-01 00:00:00"


def test_shift_timestamps_midnight_rollover() -> None:
    """The interval ending at midnight must roll back onto the previous day."""
    analytics = EnedisAnalytics([], timezone=LOCAL_TIMEZONE)
    readings = [
        {"date": "2023-03-02 00:00:00", "value": "100", "interval_length": "PT30M"}
    ]

    shifted = analytics._shift_timestamps_to_interval_start(readings)

    assert shifted[0]["date"] == "2023-03-01 23:30:00"


def test_shift_timestamps_without_interval_length_is_untouched() -> None:
    """Daily aggregates (no interval_length) are passed through as-is."""
    analytics = EnedisAnalytics([], timezone=LOCAL_TIMEZONE)
    readings = [{"date": "2023-03-01", "value": "42000"}]

    shifted = analytics._shift_timestamps_to_interval_start(readings)

    assert shifted == readings


def test_shift_timestamps_does_not_mutate_input() -> None:
    """EnedisByPDL.stats recomputes analytics from the same stored list on
    every access, so shifting must never mutate the caller's dicts in place.
    """
    analytics = EnedisAnalytics([], timezone=LOCAL_TIMEZONE)
    readings = [
        {"date": "2023-03-01 00:30:00", "value": "100", "interval_length": "PT30M"}
    ]
    original = deepcopy(readings)

    analytics._shift_timestamps_to_interval_start(readings)

    assert readings == original


def test_dst_fall_back_repeated_hour() -> None:
    """On the DST fall-back day Enedis repeats the 02:00-03:00 local hour;
    both passes must be shifted and localized without AmbiguousTimeError.
    """
    readings = [
        {"date": f"2026-10-25 {hour}:00", "value": "1000", "interval_length": "PT30M"}
        for hour in ("01:30", "02:00", "02:30", "02:00", "02:30", "03:00")
    ]
    analytics = EnedisAnalytics(readings, timezone=ZoneInfo("Europe/Paris"))

    result = analytics.get_data_analytics()

    assert [str(row["date"]) for row in result] == [
        "2026-10-25 01:00:00+02:00",
        "2026-10-25 01:30:00+02:00",
        "2026-10-25 02:00:00+02:00",
        "2026-10-25 02:30:00+02:00",
        "2026-10-25 02:00:00+01:00",
        "2026-10-25 02:30:00+01:00",
    ]


@pytest.mark.parametrize(
    "hours",
    [
        # Interval ending at 02:00 CET written as its CEST equivalent
        ("01:00", "01:30", "03:00", "03:30", "04:00"),
        # Interval ending at 02:00 CET written as the nonexistent 02:00
        ("01:00", "01:30", "02:00", "03:30", "04:00"),
    ],
)
def test_dst_spring_forward_skipped_hour(hours: tuple[str, ...]) -> None:
    """On the DST spring-forward day the 02:00-03:00 local hour does not exist;
    shifted starts must stay 30min apart without NonExistentTimeError.
    """
    readings = [
        {"date": f"2026-03-29 {hour}:00", "value": "1000", "interval_length": "PT30M"}
        for hour in hours
    ]
    analytics = EnedisAnalytics(readings, timezone=ZoneInfo("Europe/Paris"))

    result = analytics.get_data_analytics()

    assert [str(row["date"]) for row in result] == [
        "2026-03-29 00:30:00+01:00",
        "2026-03-29 01:00:00+01:00",
        "2026-03-29 01:30:00+01:00",
        "2026-03-29 03:00:00+02:00",
        "2026-03-29 03:30:00+02:00",
    ]


@pytest.mark.parametrize(
    ("duration", "expected_minutes"),
    [("PT30M", 30), ("PT1H", 60), ("PT15M", 15), ("not-a-duration", 30)],
)
def test_parse_iso8601_duration_to_minutes(
    duration: str, expected_minutes: int
) -> None:
    analytics = EnedisAnalytics([], timezone=LOCAL_TIMEZONE)
    assert analytics._parse_iso8601_duration_to_minutes(duration) == expected_minutes


def test_offpeak_classification_uses_shifted_start_timestamp() -> None:
    """Regression test for the boundary fix in _get_data_interval.

    Once dates represent the interval START (not END), the offpeak mask
    must be start-inclusive / end-exclusive; getting this wrong reclassified
    readings right at the edges of an offpeak window.
    """
    data = [
        # END of 01:00-01:30 -> shifts to 01:00 (before offpeak starts)
        {"date": "2023-03-01 01:30:00", "value": "1000", "interval_length": "PT30M"},
        # END of 01:30-02:00 -> shifts to 01:30 (first offpeak interval)
        {"date": "2023-03-01 02:00:00", "value": "1000", "interval_length": "PT30M"},
        # END of 07:30-08:00 -> shifts to 07:30 (last offpeak interval)
        {"date": "2023-03-01 08:00:00", "value": "1000", "interval_length": "PT30M"},
        # END of 08:00-08:30 -> shifts to 08:00 (offpeak window just ended)
        {"date": "2023-03-01 08:30:00", "value": "1000", "interval_length": "PT30M"},
    ]
    analytics = EnedisAnalytics(data, timezone=LOCAL_TIMEZONE)

    resultat = analytics.get_data_analytics(intervals=[("01:30:00", "08:00:00")])

    notes_by_time = {r["date"].strftime("%H:%M:%S"): r["notes"] for r in resultat}
    assert notes_by_time["01:00:00"] == "standard"
    assert notes_by_time["01:30:00"] == "offpeak"
    assert notes_by_time["07:30:00"] == "offpeak"
    assert notes_by_time["08:00:00"] == "standard"


def test_offpeak_boundaries_snap_to_reading_granularity() -> None:
    """Documents a known limitation, not a bug: classification cannot be
    more precise than the data's own step (30min for load curve data).

    A whole reading is either offpeak or standard; it is never split. So an
    offpeak window declared as 00:54-05:54 is not honoured to the minute:
    each reading is classified from its own (interval-START) timestamp, so
    the effective window silently snaps to the surrounding 30min slots
    (here: 01:00-06:00 instead of 00:54-05:54).
    """
    data = [
        # Represents [00:30, 01:00) - overlaps the declared offpeak window
        # (00:54-01:00) but is entirely "standard": the reading starts
        # before 00:54.
        {"date": "2023-03-01 01:00:00", "value": "1000", "interval_length": "PT30M"},
        # Represents [01:00, 01:30) - fully inside the declared window.
        {"date": "2023-03-01 01:30:00", "value": "1000", "interval_length": "PT30M"},
        # Represents [05:30, 06:00) - overlaps the declared offpeak window
        # (05:30-05:54) but is entirely "offpeak": the reading starts
        # before 05:54.
        {"date": "2023-03-01 06:00:00", "value": "1000", "interval_length": "PT30M"},
        # Represents [06:00, 06:30) - fully outside the declared window.
        {"date": "2023-03-01 06:30:00", "value": "1000", "interval_length": "PT30M"},
    ]
    analytics = EnedisAnalytics(data, timezone=LOCAL_TIMEZONE)

    resultat = analytics.get_data_analytics(intervals=[("00:54:00", "05:54:00")])

    notes_by_time = {r["date"].strftime("%H:%M:%S"): r["notes"] for r in resultat}
    assert notes_by_time["00:30:00"] == "standard"
    assert notes_by_time["01:00:00"] == "offpeak"
    assert notes_by_time["05:30:00"] == "offpeak"
    assert notes_by_time["06:00:00"] == "standard"


# --- start_date is inclusive (hass-myelectricaldata#156) ---------------------


def test_start_date_keeps_daily_reading_on_start_day() -> None:
    """The daily reading dated on start_date is the first one requested.

    Callers resume from the day after their last import: dropping that day's
    reading lost it for good as soon as a later day was imported with it.
    """
    data = [
        {"date": "2023-03-06", "value": "1000"},
        {"date": "2023-03-07", "value": "2000"},
    ]
    analytics = EnedisAnalytics(data, timezone=LOCAL_TIMEZONE)

    resultat = analytics.get_data_analytics(
        start_date=dt(2023, 3, 7, tzinfo=LOCAL_TIMEZONE)
    )

    assert [r["date"].date().isoformat() for r in resultat] == ["2023-03-07"]
    assert resultat[0]["value"] == 2000


def test_start_date_keeps_first_detail_interval() -> None:
    """The interval starting on start_date belongs to the first hour asked for.

    Dropping it imported that hour with only its second half-hour.
    """
    data = [
        # [00:00, 00:30) once shifted to its interval start.
        {"date": "2023-03-07 00:30:00", "value": "1000", "interval_length": "PT30M"},
        # [00:30, 01:00)
        {"date": "2023-03-07 01:00:00", "value": "3000", "interval_length": "PT30M"},
    ]
    analytics = EnedisAnalytics(data, timezone=LOCAL_TIMEZONE)

    resultat = analytics.get_data_analytics(
        start_date=dt(2023, 3, 7, tzinfo=LOCAL_TIMEZONE), groupby=True
    )

    assert len(resultat) == 1
    assert resultat[0]["value"] == 2000


def test_analytics_standalone() -> None:
    """Analytics run on their own, in a fresh interpreter."""
    code = """
from zoneinfo import ZoneInfo
from myelectricaldatapy.analytics import EnedisAnalytics
rows = EnedisAnalytics(
    [
        {"date": "2023-03-01 01:30:00", "value": "1000", "interval_length": "PT30M"},
        {"date": "2023-03-01 02:00:00", "value": "3000", "interval_length": "PT30M"},
    ],
    timezone=ZoneInfo("Europe/Paris"),
    shift_to_interval_start=False,
).get_data_analytics(
    convertKwh=True,
    intervals=[("01:30:00", "08:00:00")],
    groupby=True,
    summary=True,
    prices={"standard": {"price": 0.2}, "offpeak": {"price": 0.1}},
)
assert [(r["notes"], r["value"], r["sum_value"]) for r in rows] == [
    ("offpeak", 0.5, 0.5),
    ("offpeak", 1.5, 2.0),
], rows
"""
    subprocess.run([sys.executable, "-c", code], check=True)


def test_csv_floats_and_buffer() -> None:
    """to_csv writes floats once one value is decimal, also into a buffer."""
    data = DataCollect.model_validate(
        {
            "meter_reading": {
                "interval_reading": [
                    {
                        "value": "12",
                        "date": "2023-03-01 00:00:00",
                        "interval_length": "PT30M",
                    },
                    {
                        "value": "12.5",
                        "date": "2023-03-01 00:30:00",
                        "interval_length": "PT30M",
                    },
                ]
            }
        }
    )
    buffer = io.StringIO()
    assert data.to_csv(buffer) is None
    assert buffer.getvalue().splitlines() == [
        "date,value,interval_length",
        "2023-03-01 00:00:00,12.0,PT30M",
        "2023-03-01 00:30:00,12.5,PT30M",
    ]


def test_dst_fall_back_hourly_groups_stay_apart() -> None:
    """The two passes of the repeated 02:00 hour are two hourly rows."""
    readings = [
        {"date": f"2026-10-25 {hour}:00", "value": "1000", "interval_length": "PT30M"}
        for hour in ("01:00", "01:30", "02:00", "02:30", "02:00", "02:30", "03:00")
    ]
    analytics = EnedisAnalytics(
        readings, timezone=ZoneInfo("Europe/Paris"), shift_to_interval_start=False
    )

    result = analytics.get_data_analytics(groupby=True, summary=True)

    assert [str(row["date"]) for row in result] == [
        "2026-10-25 01:00:00+02:00",
        "2026-10-25 02:00:00+02:00",
        "2026-10-25 02:00:00+01:00",
        "2026-10-25 03:00:00+01:00",
    ]
    assert [row["value"] for row in result] == [1000.0, 1000.0, 1000.0, 500.0]
    assert [row["sum_value"] for row in result] == [1000.0, 2000.0, 3000.0, 3500.0]

    # start_date compares instants: winter-time 02:00 keeps only the second pass.
    winter = dt(2026, 10, 25, 2, 0, tzinfo=ZoneInfo("Europe/Paris"), fold=1)
    later = analytics.get_data_analytics(groupby=True, start_date=winter)
    assert [str(row["date"]) for row in later] == [
        "2026-10-25 02:00:00+01:00",
        "2026-10-25 03:00:00+01:00",
    ]
