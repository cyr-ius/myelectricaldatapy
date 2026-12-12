"""Tests  Enedis api."""

from __future__ import annotations

from datetime import datetime as dt
import json
from unittest.mock import Mock, patch

from freezegun import freeze_time
import pytest

import myelectricaldatapy
from myelectricaldatapy import (
    DAILY_CONSUM,
    DAILY_PROD,
    DETAIL_CONSUM,
    Enedis,
    EnedisByPDL,
    EnedisException,
    LimitReached,
    ServiceName,
    Subscription,
    ThrottlingError,
    UsageStats,
)
from myelectricaldatapy.const import ATTR_CONSUM
from myelectricaldatapy.types import DataCollect
from myelectricaldatapy.tz import LOCAL_TIMEZONE

from . import load_fixture
from .consts import CLIENT_ID, CLIENT_SECRET, PDL


@freeze_time("2023-01-23")
async def test_subscription(mock_enedis: Mock, session) -> None:
    """Test subscription compute."""
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription=Subscription.HPHC,
    )
    assert api.has_offpeak_hours_subscription is True


@freeze_time("2023-01-23")
async def test_address(mock_enedis: Mock, session) -> None:
    """Test subscription compute."""
    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    await api.async_update()
    assert api.address.usage_point_id == "01234567890"


@freeze_time("2023-01-23")
async def test_contract(mock_enedis: Mock, session) -> None:
    """Test subscription compute."""
    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    await api.async_update()
    assert api.contract.segment == "C5"


@freeze_time("2023-01-23")
async def test_offpeak_intervals(mock_enedis: Mock, session) -> None:
    """Test subscription compute."""
    api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session)
    await api.async_get_contract(PDL)
    assert isinstance(api.offpeaks[0], tuple)

    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    await api.async_update()
    assert isinstance(api.offpeak_intervals[0], tuple)


@freeze_time("2023-01-23")
async def test_ecowatt(mock_enedis: Mock, session) -> None:
    """Test get ecowatt."""
    api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session)
    resultat = await api.async_get_ecowatt()
    assert resultat["2023-01-22"].value == 1

    mypdl = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    mypdl.set_ecowatt_subscription(True)
    await mypdl.async_update()
    assert mypdl.ecowatt_day.message == "Pas d’alerte."


@pytest.mark.parametrize("mock_ecowatt", [True], indirect=True)
async def test_invalid_ecowatt(mock_enedis: Mock, session) -> None:
    """Test ecowatt."""

    api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session)
    resultat = await api.async_get_ecowatt()
    assert resultat.get("2023-01-22") is None


@freeze_time("2023-3-3")
async def test_tempoday(mock_enedis: Mock, session) -> None:
    """Test get tempo day."""
    api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session)
    resultat = await api.async_get_tempo()
    assert resultat["2023-03-01"] == "blue"

    mypdl = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription=Subscription.TEMPO,
    )
    mypdl.set_data_fetch(DETAIL_CONSUM)
    await mypdl.async_update()
    resultat = mypdl.stats["consumption"]
    assert mypdl.tempo == "blue"


@freeze_time("2023-3-3")
async def test_tempo_infos(mock_enedis: Mock, session) -> None:
    """Test get tempo day."""
    api = EnedisByPDL(
        pdl=PDL,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        session=session,
        subscription=Subscription.TEMPO,
    )
    await api.async_update()
    assert api.tempo_days.red == 5
    assert api.tempo_prices.standard.blue == 0.1654
    assert api.tempo_prices.offpeak.blue == 0.1356


@freeze_time("2023-03-01")
async def test_check_offpeak(mock_enedis, session) -> None:
    """Test off-peak hour detection against the real contract's schedule.

    contract.json's offpeak_hours is "HC (1H30-8H00;12H30-14H00)". Patches
    the HTTP layer (not async_get_contract itself) so the real parsing in
    Enedis.async_get_contract runs and populates self.offpeaks.
    """

    api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session)
    assert await api.async_has_offpeak(PDL) is True

    # 03:00 falls inside the 01:30-08:00 off-peak window
    assert (
        await api.async_check_offpeak(PDL, dt(2023, 3, 1, 3, 0, tzinfo=LOCAL_TIMEZONE))
        is True
    )
    # exactly on the lower bound is excluded (start, end] convention
    assert (
        await api.async_check_offpeak(PDL, dt(2023, 3, 1, 1, 30, tzinfo=LOCAL_TIMEZONE))
        is False
    )
    # exactly on the upper bound is included
    assert (
        await api.async_check_offpeak(PDL, dt(2023, 3, 1, 8, 0, tzinfo=LOCAL_TIMEZONE))
        is True
    )
    # standard hours, not off-peak
    assert (
        await api.async_check_offpeak(PDL, dt(2023, 3, 1, 10, 0, tzinfo=LOCAL_TIMEZONE))
        is False
    )
    # second window 12:30-14:00
    assert (
        await api.async_check_offpeak(PDL, dt(2023, 3, 1, 13, 0, tzinfo=LOCAL_TIMEZONE))
        is True
    )


async def test_valid_access(mock_enedis: Mock, session) -> None:  # pylint: disable=unused-argument
    """Test access."""
    api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session)
    resultat = await api.async_valid_access(PDL)
    assert resultat.valid is True

    resultat = await api.async_has_access(PDL)
    assert resultat is True


@pytest.mark.parametrize("mock_access", [True], indirect=True)
async def test_invalid_access(mock_enedis: Mock, session) -> None:
    """Test access."""

    api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session)
    resultat = await api.async_valid_access(PDL)
    assert resultat.quota_reached is True


async def test_fetch_data(mock_enedis, session) -> None:
    """Test fetch data."""
    with patch.object(
        myelectricaldatapy.auth.EnedisAuth, "async_request", return_value=mock_enedis
    ):
        api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session)
        resultat = await api.async_fetch_datas(
            service=DETAIL_CONSUM,
            pdl=PDL,
            start=dt.strptime("2022-12-30", "%Y-%m-%d").replace(tzinfo=LOCAL_TIMEZONE),
            end=dt.strptime("2022-12-31", "%Y-%m-%d").replace(tzinfo=LOCAL_TIMEZONE),
        )
        assert (
            resultat["meter_reading"]["interval_reading"]
            == mock_enedis["meter_reading"]["interval_reading"]
        )


async def test_force_refresh(
    mock_enedis: Mock,  # pylint: disable=unused-argument
    session,
) -> None:
    """Test refresh object."""

    api = EnedisByPDL(
        pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
    )
    api.set_data_fetch(DETAIL_CONSUM)
    await api.async_update()
    save_refresh = api.last_refresh
    await api.async_update()
    assert api.last_refresh == save_refresh
    await api.async_update(force_refresh=True)
    assert api.last_refresh != save_refresh


async def test_exception(
    mock_enedis: Mock,  # pylint: disable=unused-argument
    session,
) -> None:
    """Tests raise exception."""
    with patch.object(
        myelectricaldatapy.Enedis,
        "async_valid_access",
        side_effect=LimitReached("Limit reached"),
    ):
        api = EnedisByPDL(
            pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
        )
        api.set_data_fetch(DETAIL_CONSUM)
        try:
            await api.async_update()
        except EnedisException:
            pass
        assert api.last_access is not None
        assert api.access is None

    with patch.object(
        myelectricaldatapy.Enedis,
        "async_get_details_consumption",
        side_effect=LimitReached("Limit reached"),
    ):
        api = EnedisByPDL(
            pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
        )
        api.set_data_fetch(DETAIL_CONSUM)
        try:
            await api.async_update()
        except LimitReached:
            pass
        assert api.last_access is not None
        assert api.access.valid is True

    with patch.object(
        myelectricaldatapy.Enedis,
        "async_get_details_consumption",
        side_effect=EnedisException("Error"),
    ):
        api = EnedisByPDL(
            pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
        )
        api.set_data_fetch(DETAIL_CONSUM)
        api.set_data_fetch("daily_production")
        try:
            await api.async_update()
            await api.async_update()
        except EnedisException:
            pass
        assert api.last_access is not None
        assert api.access.valid is True


async def test_details_throttling_propagates(
    mock_access,
    session,
) -> None:
    """A ThrottlingError raised while fetching a load curve must reach the caller.

    Regression test: ``Enedis._async_get_details`` used to catch every
    ``EnedisException`` and only log it, so callers (and their
    ``next_access_time`` back-off logic) never saw the throttling.
    """
    throttling = ThrottlingError("Throttled", next_access_time="2026-12-12T15:00:00Z")
    with (
        patch.object(
            myelectricaldatapy.Enedis,
            "async_valid_access",
            return_value=mock_access,
        ),
        patch.object(
            myelectricaldatapy.auth.EnedisAuth,
            "async_request",
            side_effect=throttling,
        ),
    ):
        api = EnedisByPDL(
            pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
        )
        api.set_data_fetch(DETAIL_CONSUM)
        with pytest.raises(ThrottlingError) as exc_info:
            await api.async_update()
        assert exc_info.value.next_access_time == "2026-12-12T15:00:00Z"


async def test_details_use_one_batch_call(session) -> None:
    """A load curve over any range is fetched with one ``batch`` call."""
    payload = json.loads(load_fixture("detail.json"))
    with patch.object(
        myelectricaldatapy.auth.EnedisAuth, "async_request", return_value=payload
    ) as request:
        api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session)
        data = await api.async_get_details_consumption(
            PDL,
            dt(2023, 1, 1, tzinfo=LOCAL_TIMEZONE),
            dt(2023, 3, 1, tzinfo=LOCAL_TIMEZONE),
        )

    request.assert_awaited_once_with(
        path=f"/enedis/consumption/detail/batch/{PDL}",
        params={"start": "2023-01-01", "end": "2023-03-01", "use_cache": "true"},
    )
    assert len(data.meter_reading.interval_reading) == 144
    assert data.meter_reading.interval_reading[0].date == "2023-03-01 00:00:00"


async def test_details_other_error_returns_none(session) -> None:
    """A non-quota error (e.g. NO_DATA before activation) is logged, not raised."""
    with patch.object(
        myelectricaldatapy.auth.EnedisAuth,
        "async_request",
        side_effect=EnedisException("No consumption data available"),
    ):
        api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session)
        assert (
            await api.async_get_details_consumption(
                PDL,
                dt(2023, 1, 1, tzinfo=LOCAL_TIMEZONE),
                dt(2023, 1, 8, tzinfo=LOCAL_TIMEZONE),
            )
            is None
        )


# --- refetch when the requested range moves (hass-myelectricaldata#155) -------

DAILY = DataCollect.model_validate(json.loads(load_fixture("daily.json")))


def _local_day(value: str) -> dt:
    return dt.strptime(value, "%Y-%m-%d").replace(tzinfo=LOCAL_TIMEZONE)


@freeze_time("2023-03-08 06:00:00")
async def test_moved_start_is_fetched_again_the_same_day(
    mock_enedis: Mock,  # pylint: disable=unused-argument
    session,
) -> None:
    """A later start set after a successful collection must reach the API."""
    with patch.object(
        myelectricaldatapy.Enedis, "async_get_daily_consumption", return_value=DAILY
    ) as fetch:
        api = EnedisByPDL(
            pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
        )
        api.set_data_fetch(DAILY_CONSUM, start=_local_day("2023-03-05"))
        await api.async_update()
        assert fetch.call_count == 1

        # Same range again: no call spent, collected data still exposed.
        api.set_data_fetch(DAILY_CONSUM, start=_local_day("2023-03-05"))
        await api.async_update()
        assert fetch.call_count == 1
        assert api.stats[ATTR_CONSUM]

        # Resumed from a later day (part of the range imported meanwhile).
        api.set_data_fetch(DAILY_CONSUM, start=_local_day("2023-03-07"))
        await api.async_update()
        assert fetch.call_count == 2
        assert fetch.call_args.args[1] == _local_day("2023-03-07")


@freeze_time("2023-03-08 06:00:00")
async def test_moved_start_only_refetches_its_own_mode(
    mock_enedis: Mock,  # pylint: disable=unused-argument
    session,
) -> None:
    """Moving one mode's range must not spend a call on the other mode."""
    with (
        patch.object(
            myelectricaldatapy.Enedis,
            "async_get_daily_consumption",
            return_value=DAILY,
        ) as consumption,
        patch.object(
            myelectricaldatapy.Enedis,
            "async_get_daily_production",
            return_value=DAILY,
        ) as production,
    ):
        api = EnedisByPDL(
            pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
        )
        api.set_data_fetch(DAILY_CONSUM, start=_local_day("2023-03-05"))
        api.set_data_fetch(DAILY_PROD, start=_local_day("2023-03-05"))
        await api.async_update()
        assert (consumption.call_count, production.call_count) == (1, 1)

        api.set_data_fetch(DAILY_CONSUM, start=_local_day("2023-03-07"))
        await api.async_update()
        assert (consumption.call_count, production.call_count) == (2, 1)


async def test_collected_range_is_fetched_again_after_midnight(
    mock_enedis: Mock,  # pylint: disable=unused-argument
    session,
) -> None:
    """The daily cache reset still refetches an unchanged range."""
    with (
        freeze_time("2023-03-08 06:00:00") as frozen,
        patch.object(
            myelectricaldatapy.Enedis,
            "async_get_daily_consumption",
            return_value=DAILY,
        ) as fetch,
    ):
        api = EnedisByPDL(
            pdl=PDL, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, session=session
        )
        api.set_data_fetch(DAILY_CONSUM, start=_local_day("2023-03-05"))
        await api.async_update()
        assert fetch.call_count == 1

        frozen.move_to("2023-03-09 06:00:00")
        await api.async_update()
        assert fetch.call_count == 2


# --- context manager, quotas, concurrency, stats cache ------------------------


async def test_pdl_context_manager_closes_owned_session() -> None:
    async with EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET) as pdl:
        session = pdl._api.auth.session
        assert not session.closed
    assert session.closed


async def test_pdl_context_manager_keeps_given_session(session) -> None:
    async with EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET, session=session):
        pass
    assert not session.closed


def _usage_stats(cached_requests: int) -> UsageStats:
    return UsageStats(
        cached_requests=cached_requests,
        no_cache_requests=0,
        cached_limit=500,
        no_cache_limit=50,
        date="2023-03-08",
    )


@freeze_time("2023-03-08 06:00:00")
async def test_usage_stats_exposed(mock_enedis: Mock, session) -> None:
    api = EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET, session=session)
    await api.async_update()
    assert api.usage_stats.cached_remaining == 499


@freeze_time("2023-03-08 06:00:00")
async def test_quota_reached_short_circuits(mock_enedis: Mock, session) -> None:
    """No data call is spent once the daily quota is used up."""
    with (
        patch.object(
            myelectricaldatapy.Enedis,
            "async_get_usage_stats",
            return_value=_usage_stats(500),
        ),
        patch.object(
            myelectricaldatapy.Enedis, "async_get_daily_consumption", return_value=DAILY
        ) as fetch,
        patch.object(myelectricaldatapy.Enedis, "async_get_contracts") as contracts,
    ):
        api = EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET, session=session)
        api.set_data_fetch(DAILY_CONSUM)
        with pytest.raises(LimitReached, match="Daily API quota reached"):
            await api.async_update()
        fetch.assert_not_called()
        contracts.assert_not_called()
        assert api.usage_stats.cached_remaining == 0


@freeze_time("2023-03-08 06:00:00")
async def test_quota_reached_with_everything_cached(mock_enedis: Mock, session) -> None:
    """Nothing left to fetch: an exhausted quota does not fail the update."""
    api = EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET, session=session)
    api.set_data_fetch(DAILY_CONSUM)
    await api.async_update()
    with patch.object(
        myelectricaldatapy.Enedis,
        "async_get_usage_stats",
        return_value=_usage_stats(500),
    ):
        await api.async_update()
    assert api.stats[ATTR_CONSUM]


@freeze_time("2023-03-08 06:00:00")
async def test_usage_stats_failure_is_only_logged(
    mock_enedis: Mock, session, caplog
) -> None:
    with patch.object(
        myelectricaldatapy.Enedis,
        "async_get_usage_stats",
        side_effect=EnedisException("boom"),
    ):
        api = EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET, session=session)
        api.set_data_fetch(DAILY_CONSUM)
        await api.async_update()
    assert api.usage_stats is None
    assert api.has_collected is True
    assert "Could not read the API quotas" in caplog.text


@freeze_time("2023-03-03")
async def test_optional_fetch_failure_keeps_other_results(
    mock_enedis: Mock, session
) -> None:
    """One failing item does not lose the others fetched concurrently."""
    with (
        patch.object(
            myelectricaldatapy.Enedis,
            "async_get_ecowatt",
            side_effect=EnedisException("ecowatt down"),
        ),
        patch.object(
            myelectricaldatapy.Enedis, "async_get_max_power", return_value=DAILY
        ),
        patch.object(
            myelectricaldatapy.Enedis,
            "async_get_address",
            side_effect=EnedisException("address down"),
        ),
    ):
        api = EnedisByPDL(
            PDL,
            CLIENT_ID,
            CLIENT_SECRET,
            session=session,
            subscription=Subscription.TEMPO,
        )
        api.set_ecowatt_subscription(True)
        api.set_maxpower_subscription(True)
        with pytest.raises(EnedisException, match="ecowatt down"):
            await api.async_update()

    assert api.ecowatt is None
    assert api.address is None  # only logged
    assert api.max_power is DAILY
    assert api.contract.segment == "C5"
    assert api.tempo_historics["2023-03-01"] == "blue"
    assert api.tempo_days.red == 5

    # The next update only fetches what is missing.
    await api.async_update()
    assert api.ecowatt is not None
    assert api.tempo_prices is not None


@freeze_time("2023-01-23")
async def test_offpeak_intervals_from_contract(mock_enedis: Mock, session) -> None:
    api = EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET, session=session)
    await api.async_update()
    assert api.offpeak_intervals == api.contract.offpeak_intervals
    assert api.offpeak_intervals == [("1H30", "8H00"), ("12H30", "14H00")]

    # Intervals given by the caller are not overwritten by the next updates.
    api.set_data_fetch(DAILY_CONSUM, intervals=[("01:00", "05:00")])
    await api.async_update()
    assert api.offpeak_intervals == [("01:00", "05:00")]


@freeze_time("2023-03-08 06:00:00")
async def test_stats_are_cached(mock_enedis: Mock, session) -> None:
    """Stats are computed once, again only when one of their inputs changes."""
    from myelectricaldatapy.analytics import EnedisAnalytics

    with patch(
        "myelectricaldatapy.analytics.EnedisAnalytics", wraps=EnedisAnalytics
    ) as analytics:
        api = EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET, session=session)
        api.set_data_fetch(DAILY_CONSUM)
        await api.async_update()
        first = api.stats
        assert api.stats is first
        assert analytics.call_count == 1

        api.set_data_fetch(DAILY_CONSUM, prices={"standard": {"price": 0.2}})
        assert api.stats[ATTR_CONSUM][0]["price"] > 0
        assert analytics.call_count == 2

        api.offer = None
        api.stats  # noqa: B018
        assert analytics.call_count == 3

        await api.async_refresh_collects()
        api.stats  # noqa: B018
        assert analytics.call_count == 4


@freeze_time("2023-03-08 06:00:00")
async def test_set_data_fetch_accepts_service_name(mock_enedis: Mock, session) -> None:
    with patch.object(
        myelectricaldatapy.Enedis, "async_get_daily_consumption", return_value=DAILY
    ) as fetch:
        api = EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET, session=session)
        api.set_data_fetch(ServiceName.DAILY_CONSUMPTION)
        await api.async_update()
    assert fetch.call_count == 1
    assert api.stats[ATTR_CONSUM]


@freeze_time("2023-03-08 06:00:00")
async def test_fetch_data_alias_is_deprecated(mock_enedis: Mock, session) -> None:
    api = EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET, session=session)
    api.set_data_fetch(DAILY_CONSUM)
    with pytest.warns(DeprecationWarning, match="async_refresh_collects"):
        await api._async_fetch_data()
    assert api.has_collected is True
