"""Class for my PDL."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime as dt, timedelta, tzinfo as _tzinfo
import logging
import re
from types import TracebackType
from typing import Any, Literal, Self
import warnings

from aiohttp import ClientSession
from pydantic import BaseModel, ValidationError

from .api import Enedis
from .auth import URL
from .const import (
    ATTR_CONSUM,
    ATTR_CUM_PRICE,
    ATTR_CUM_VALUE,
    ATTR_END,
    ATTR_FN,
    ATTR_INTERVALS,
    ATTR_PRICE,
    ATTR_PRICES,
    ATTR_PROD,
    ATTR_START,
    CONF_VALUE,
    DAILY_CONSUM,
    DAILY_PROD,
    DETAIL_CONSUM,
    DETAIL_PROD,
)
from .exceptions import EnedisException, LimitReached
from .types import (
    AccessResponse,
    Contract,
    Cum,
    DataCollect,
    EcowattDay,
    EcowattMapping,
    EnergyCollect,
    EnergyOffer,
    Mode,
    Prices,
    ServiceName,
    Subscription,
    TempoDays,
    TempoMapping,
    UsagePoint,
    UsageStats,
)
from .tz import as_local, local_now, set_local_timezone

logger = logging.getLogger(__name__)

# Per-mode flag in EnedisByPDL._params: the range was fetched successfully.
_COLLECTED = "collected"


def _dump(model: BaseModel | None) -> dict[str, Any]:
    """Return a plain mapping for a model, dropping unset/``None`` entries."""
    return model.model_dump(exclude_none=True) if model is not None else {}


class EnedisByPDL:
    """Enedis by PDL class.

    This class allows you to obtain information specific to a connection point.

    The "set_data_fetch" function allows you to specify the collection parameters
    The "async_update" (or "async_refresh_collects") function fetches the data
    The result is displayed in the property: stats

    Usable as an async context manager: a session created by the library is
    closed on exit, a session given by the caller is left open.
    """

    def __init__(
        self,
        pdl: str,
        client_id: str,
        client_secret: str,
        subscription: Subscription = Subscription.STANDARD,
        session: ClientSession | None = None,
        timeout: int = 30,
        timezone: _tzinfo | None = None,
        base_url: str = URL,
        max_retries: int = 0,
        max_wait: float = 60.0,
    ) -> None:
        """Initialize.

        client_id / client_secret: the OAuth 2.0 credentials shown in the
            "Mon compte" page of MyElectricalData.

        timezone: the timezone to interpret naive datetimes in (e.g. Home
            Assistant's hass.config.time_zone / dt_util.get_default_time_zone()).
            Defaults to the host machine's timezone, which has no reason to
            match the consuming application's configured timezone.

        max_retries / max_wait: retries of throttled requests and the longest
            wait (seconds) accepted between them.
        """
        self._owns_session = session is None
        session = ClientSession() if session is None else session
        self._api: Enedis = Enedis(
            client_id,
            client_secret,
            session,
            timeout,
            base_url,
            max_retries=max_retries,
            max_wait=max_wait,
        )
        self.pdl = pdl
        self._timezone = timezone
        self._connected: bool = False
        self._ecowatt_subs: bool = False
        self._maxpower_subs: bool = False
        self._convert_kwh: bool = True
        self._params: dict[Mode, dict[str, Any]] = {}
        self.subscription: Subscription = subscription
        self.access: AccessResponse | None = None
        self.address: UsagePoint | None = None
        self.contract: Contract | None = None
        self.ecowatt: EcowattMapping | None = None
        self.has_collected: bool = False
        self.has_parameters: bool = False
        self.offpeak_intervals: list[tuple[str, str]] = []
        self.last_access: dt = local_now()
        self._update_lock = asyncio.Lock()
        self.last_refresh: date | None = None
        self.max_power: DataCollect | None = None
        self._stats_cache: dict[str, Any] | None = None
        self._tempo_historics: TempoMapping | None = None
        self.tempo_days: TempoDays | None = None
        self.tempo_prices: Prices | None = None
        self._offer: EnergyOffer | None = None
        self.usage_stats: UsageStats | None = None

        if timezone is not None:
            set_local_timezone(timezone)

    async def __aenter__(self) -> Self:
        """Enter the context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the session if the library created it."""
        if self._owns_session:
            await self.async_close()

    @property
    def offer(self) -> EnergyOffer | None:
        """Offer selected for the PDL on MyElectricalData."""
        return self._offer

    @offer.setter
    def offer(self, value: EnergyOffer | None) -> None:
        self._offer = value
        self._invalidate_stats()

    @property
    def tempo_historics(self) -> TempoMapping | None:
        """Tempo colour per day."""
        return self._tempo_historics

    @tempo_historics.setter
    def tempo_historics(self, value: TempoMapping | None) -> None:
        self._tempo_historics = value
        self._invalidate_stats()

    def _invalidate_stats(self) -> None:
        """Drop the cached statistics: one of their inputs changed."""
        self._stats_cache = None

    @property
    def is_connected(self) -> bool:
        """Connect state."""
        return self.access is not None and self.access.valid is True

    @property
    def has_intervals(self) -> bool:
        """Intervals exist."""
        return len(self.offpeak_intervals) > 0

    @property
    def has_tempo_subscription(self) -> bool:
        """Tempo subscription status."""
        return self.subscription == Subscription.TEMPO

    @property
    def has_offpeak_hours_subscription(self) -> bool:
        """Offpeak hours subscription status."""
        return self.subscription == Subscription.HPHC

    @property
    def has_standard_subscription(self) -> bool:
        """Standard subscription status."""
        return self.subscription == Subscription.STANDARD

    @property
    def has_ecowatt_subscription(self) -> bool:
        """Ecowatt subscription status."""
        return self._ecowatt_subs

    @property
    def has_maxpower_subscription(self) -> bool:
        """Max power subscription status."""
        return self._maxpower_subs

    @property
    def ecowatt_day(self) -> EcowattDay | None:
        """ecowatt."""
        str_date = local_now().strftime("%Y-%m-%d")
        return self.ecowatt.get(str_date) if self.ecowatt is not None else None

    @property
    def tempo(self) -> str | None:
        """Tempo day."""
        str_date = local_now().strftime("%Y-%m-%d")
        return (
            self.tempo_historics.get(str_date)
            if self.tempo_historics is not None
            else None
        )

    @property
    def tempo_next(self) -> str | None:
        """Tempo next days."""
        str_date = (local_now() + timedelta(days=1)).strftime("%Y-%m-%d")
        return (
            self.tempo_historics.get(str_date)
            if self.tempo_historics is not None
            else None
        )

    @property
    def power_kva(self) -> int | None:
        """Subscribed power of the contract in kVA (``"9 kVA"`` -> ``9``)."""
        power = self.contract.subscribed_power if self.contract else None
        match = re.match(r"\s*(\d+)", power or "")
        return int(match.group(1)) if match else None

    @property
    def prod_prices(self) -> Prices | None:
        """Production resel price."""
        return self._params.get(ATTR_PROD, {}).get(ATTR_PRICES)

    @property
    def offer_prices(self) -> Prices | None:
        """Prices (with subscription) of the offer selected on MyElectricalData."""
        return self.offer.to_prices() if self.offer is not None else None

    @property
    def consum_prices(self) -> Prices | None:
        """Consumption prices: the ones given to set_data_fetch, else the offer's.

        Given prices without a subscription take the monthly subscription of
        the offer selected on MyElectricalData (``subscription=0`` counts none).
        """
        prices: Prices | None = self._params.get(ATTR_CONSUM, {}).get(ATTR_PRICES)
        if prices is None:
            return self.offer_prices
        if prices.subscription is None and self.offer is not None:
            return prices.model_copy(
                update={"subscription": self.offer.subscription_price}
            )
        return prices

    @property
    def stats(self) -> dict[str, Any]:
        """Statistics, computed once until their inputs change."""
        if self._stats_cache is None:
            self._stats_cache = self._compute_stats()
        return self._stats_cache

    def _compute_stats(self) -> dict[str, Any]:
        """Compute the statistics of every collected mode."""
        # Imported here: pandas is optional and only needed for the stats.
        try:
            from .analytics import EnedisAnalytics
        except ImportError as error:
            raise ImportError(
                "EnedisByPDL.stats needs pandas: "
                'pip install "myelectricaldatapy[analytics]"'
            ) from error

        stats: dict[str, Any] = {}
        for mode, params in self._params.items():
            data = params.get("data", [])
            prices = self.consum_prices if mode == ATTR_CONSUM else self.prod_prices
            # The v2 gateway already stamps load curve points at the START
            # of their interval: shifting them again would move them 30 min early.
            analytics = EnedisAnalytics(
                data, timezone=self._timezone, shift_to_interval_start=False
            )
            resultat = analytics.get_data_analytics(
                convertKwh=self._convert_kwh,
                intervals=params.get(ATTR_INTERVALS, []),
                groupby=True,
                summary=True,
                prices=_dump(prices),
                cum_value=_dump(params.get(ATTR_CUM_VALUE)),
                cum_price=_dump(params.get(ATTR_CUM_PRICE)),
                start_date=params.get(ATTR_START),
                tempo=self.tempo_historics,
            )
            stats.update({mode: resultat})
        return stats

    def _cache_is_stale(self) -> bool:
        """Return True when the cached data belongs to a past calendar day.

        The Enedis daily call quota resets at local midnight, so a day change
        is the right trigger to drop the cache and refetch.
        """
        return self.last_access.date() != local_now().date()

    def _reset_daily_cache(self) -> None:
        """Drop every per-day cached attribute so the next update refetches it."""
        self.access = None
        self.contract = None
        self.address = None
        self.ecowatt = None
        self.max_power = None
        self.has_collected = False
        for params in self._params.values():
            params.pop(_COLLECTED, None)
        self.tempo_historics = None
        self.tempo_days = None
        self.tempo_prices = None
        self.offer = None
        self._invalidate_stats()

    def _has_pending_fetches(self) -> bool:
        """Return True when the next update has data to fetch."""
        return (
            (
                self.has_collected is False
                and (
                    self.contract is None or self.address is None or self.offer is None
                )
            )
            or (self.ecowatt is None and self.has_ecowatt_subscription)
            or (self.max_power is None and self.has_maxpower_subscription)
            or (
                self.has_tempo_subscription
                and (
                    self.tempo_historics is None
                    or self.tempo_prices is None
                    or self.tempo_days is None
                )
            )
            or (self.has_parameters and self.has_collected is False)
        )

    async def _async_update_usage_stats(self) -> None:
        """Read the API quotas of the account; a failure is only logged."""
        try:
            self.usage_stats = await self._api.async_get_usage_stats()
        except EnedisException as error:
            logger.warning("Could not read the API quotas: %s", error)
            self.usage_stats = None

    async def async_update(self, force_refresh: bool = False) -> None:
        """Update data."""
        async with self._update_lock:
            await self._async_update(force_refresh)

    async def _async_update(self, force_refresh: bool = False) -> None:
        """Update data (serialized by async_update's lock)."""

        if force_refresh or self._cache_is_stale():
            self._reset_daily_cache()

        try:
            self.access = await self._api.async_valid_access(self.pdl)
            if self.access is not None and self.access.quota_reached:
                raise LimitReached(self.access.information or "Quota reached")

            if self.is_connected is False:
                raise EnedisException("Api access not valid")

            await self._async_update_usage_stats()
            if (
                self.usage_stats is not None
                and self.usage_stats.cached_remaining == 0
                and self._has_pending_fetches()
            ):
                raise LimitReached(
                    "Daily API quota reached "
                    f"({self.usage_stats.cached_requests}/"
                    f"{self.usage_stats.cached_limit} requests on "
                    f"{self.usage_stats.date.isoformat()})"
                )

            await self._async_update_items()

            if self.has_parameters and self.has_collected is False:
                await self.async_refresh_collects()
                self.last_refresh = local_now()

        finally:
            self.last_access = local_now()
            self._invalidate_stats()

    async def _async_logged[T](self, call: Awaitable[T]) -> T | None:
        """Await an optional item: its failure is only logged."""
        try:
            return await call
        except EnedisException as error:
            logger.warning(error)
            return None

    async def _async_update_items(self) -> None:
        """Fetch the independent items of the PDL concurrently.

        Contract, address and offer failures are only logged. The first error
        of the other items (ecowatt, max power, tempo) is raised once every
        successful result has been kept.
        """
        start = local_now() - timedelta(days=1095)
        end = local_now() + timedelta(days=1)

        calls: dict[str, Awaitable[Any]] = {}
        if self.has_collected is False:
            if self.contract is None:
                calls["contract"] = self._async_logged(
                    self._api.async_get_contract(self.pdl)
                )
            if self.address is None:
                calls["address"] = self._async_logged(
                    self._api.async_get_address(self.pdl)
                )
            if self.offer is None:
                calls["offer"] = self._async_logged(
                    self._api.async_get_selected_offer(self.pdl)
                )
        if self.ecowatt is None and self.has_ecowatt_subscription:
            calls["ecowatt"] = self._api.async_get_ecowatt(start, end)
        if self.max_power is None and self.has_maxpower_subscription:
            calls["max_power"] = self._api.async_get_max_power(self.pdl, start, end)
        if self.has_tempo_subscription:
            if self.tempo_historics is None:
                calls["tempo_historics"] = self._api.async_get_tempo(start, end)
            if self.tempo_days is None:
                calls["tempo_days"] = self._api.async_get_tempo_days()

        results = await asyncio.gather(*calls.values(), return_exceptions=True)
        error: BaseException | None = None
        for name, result in zip(calls, results, strict=True):
            if isinstance(result, BaseException):
                error = error or result
            elif result is not None:
                setattr(self, name, result)
                if name == "contract":
                    self.offpeak_intervals = result.offpeak_intervals
        if error is not None:
            raise error

        # Tempo prices depend on the contract (power) and the offer.
        if self.tempo_prices is None and self.has_tempo_subscription:
            if self.offer is not None and self.offer.offer_type == "TEMPO":
                self.tempo_prices = self.offer_prices
            else:
                self.tempo_prices = await self._api.async_get_tempo_prices(
                    power_kva=self.power_kva
                )

    def set_ecowatt_subscription(self, activate: bool = False) -> None:
        """Enable or Disable Ecowatt Subscription."""
        self._ecowatt_subs = activate is True

    def set_maxpower_subscription(self, activate: bool = False) -> None:
        """Enable or Disable Max power Subscription."""
        self._maxpower_subs = activate is True

    def _set_intervals(self, mode: Mode, intervals: list[tuple[str, str]]) -> None:
        """Set intervals."""
        if isinstance(intervals, list):
            self.offpeak_intervals = intervals
            self._params[mode].update({ATTR_INTERVALS: intervals})
            self._invalidate_stats()

    def _set_prices(self, mode: Mode, prices: Prices | Mapping[str, Any]) -> None:
        """Set prices."""
        try:
            model = (
                prices if isinstance(prices, Prices) else Prices.model_validate(prices)
            )
        except ValidationError as error:
            logger.error("Format is incorrect (%s)", error)
            return

        self._params[mode].update({ATTR_PRICES: model})
        self._invalidate_stats()

    def _set_cumsum(
        self,
        mode: Mode,
        form: Literal["value", "price"],
        cum_sum: Cum | Mapping[str, Any],
    ) -> None:
        """Set cumulative summary."""
        try:
            model = cum_sum if isinstance(cum_sum, Cum) else Cum.model_validate(cum_sum)
        except ValidationError as error:
            logger.error("Format is incorrect (%s)", error)
            return

        self._params[mode].update({f"cum_{form}".lower(): model})
        self._invalidate_stats()

    def set_data_fetch(
        self,
        service: EnergyCollect | ServiceName,
        start: dt | None = None,
        end: dt | None = None,
        intervals: list[tuple[str, str]] | None = None,
        prices: Prices | Mapping[str, Any] | None = None,
        cum_value: Cum | Mapping[str, Any] | None = None,
        cum_price: Cum | Mapping[str, Any] | None = None,
        convert_kwh: bool = True,
    ) -> None:
        """Set parameters for data fetching.

        service: type of data collected
        start: date of begin to collect data
        end: date of end to collect data
        intervals: offpeak hours range - ex: [("01:00","05:00"),("12:00","14:00")]
        prices: price for standard interval and offpeak interval
        cum_sum: Cumulative kwh value of start
        cum_price: Cumulative price of start
        convert_kwh: whether to convert kWh to Wh
        """
        funcs: dict[str, Callable[..., Any]] = {
            DAILY_PROD: self._api.async_get_daily_production,
            DETAIL_PROD: self._api.async_get_details_production,
            DAILY_CONSUM: self._api.async_get_daily_consumption,
            DETAIL_CONSUM: self._api.async_get_details_consumption,
        }
        days = 1095 if service in [DAILY_PROD, DAILY_CONSUM] else 7
        mode: Mode = (
            ATTR_CONSUM if service in [DAILY_CONSUM, DETAIL_CONSUM] else ATTR_PROD
        )
        func = funcs[service]
        dt_start = as_local(start) if start else local_now() - timedelta(days=days)
        dt_end = as_local(end) if end else local_now() + timedelta(days=1)

        params: dict[str, Any] = {
            ATTR_FN: func,
            ATTR_START: dt_start,
            ATTR_END: dt_end,
        }
        previous = self._params.get(mode, {})
        # An unset start/end drifts with the clock: only its day matters (the
        # API range is day-based). A given start is compared exactly, so a
        # detail import resumed later the same day is fetched again.
        if previous.get(_COLLECTED) and (
            previous[ATTR_FN] == func
            and (
                previous[ATTR_START] == dt_start
                if start
                else previous[ATTR_START].date() == dt_start.date()
            )
            and previous[ATTR_END].date() == dt_end.date()
        ):
            # Same range as the one already fetched today: keep it so the
            # next update doesn't spend an API call on it again.
            params.update({_COLLECTED: True, "data": previous.get("data", [])})
        else:
            # New mode, or a caller resuming from another start (e.g. after
            # importing part of a catch-up): fetch it on the next update
            # instead of waiting for the daily cache reset at midnight.
            self.has_collected = False
        self._params[mode] = params

        if intervals:
            self._set_intervals(mode, intervals)
        if prices:
            self._set_prices(mode, prices)
        if cum_value:
            self._set_cumsum(mode, CONF_VALUE, cum_value)
        if cum_price:
            self._set_cumsum(mode, ATTR_PRICE, cum_price)

        self._convert_kwh = convert_kwh
        self.has_parameters = True
        self._invalidate_stats()

    async def _async_fetch_data(self) -> None:
        """Deprecated alias of :meth:`async_refresh_collects`."""
        warnings.warn(
            "EnedisByPDL._async_fetch_data is deprecated, "
            "use async_refresh_collects instead",
            DeprecationWarning,
            stacklevel=2,
        )
        await self.async_refresh_collects()

    async def async_refresh_collects(self) -> None:
        """Fetch the data collects set with :meth:`set_data_fetch`.

        Ranges already fetched (since they were set or the daily cache reset)
        are not requested again. The execution of this method updates the
        property: stats.
        """
        try:
            await self._async_refresh_collects()
        finally:
            self._invalidate_stats()

    async def _async_refresh_collects(self) -> None:
        """Fetch the pending data collects."""

        for mode, attr in self._params.items():
            if attr.get(_COLLECTED):
                # Already fetched since its range was last set or the daily
                # cache reset: don't spend another call of the daily quota.
                continue
            start = attr[ATTR_START]
            end = attr[ATTR_END]
            fn = attr[ATTR_FN]

            try:
                dataset: DataCollect | None = await fn(self.pdl, start, end)
            except LimitReached as error:
                # A paginated (detail) fetch may have already collected some
                # chunks before hitting the quota/throttle wall. Persist that
                # partial progress -- same as a normal successful fetch --
                # instead of losing it and re-requesting the whole range
                # (and the same wall) on the next cycle.
                partial = error.partial_data
                readings = partial.meter_reading.interval_reading if partial else []
                if readings:
                    self._params[mode].update(
                        {
                            "data": [
                                reading.model_dump(exclude_none=True)
                                for reading in readings
                            ]
                        }
                    )
                raise

            if dataset is None:
                raise EnedisException("Data collection is empty")

            readings = dataset.meter_reading.interval_reading
            if len(readings) == 0:
                raise EnedisException("Data collection is empty")

            self._params[mode].update(
                {
                    "data": [
                        reading.model_dump(exclude_none=True) for reading in readings
                    ],
                    _COLLECTED: True,
                }
            )

        self.has_collected = True

    async def async_close(self) -> None:
        """Close the session."""
        if self._api.auth.session:
            await self._api.auth.session.close()
