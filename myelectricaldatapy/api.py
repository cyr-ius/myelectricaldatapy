"""Class for the MyElectricalData v2 API (https://www.v2.myelectricaldata.fr)."""

from collections.abc import Generator
from datetime import UTC, date, datetime as dt, timedelta
import logging
import re
from types import TracebackType
from typing import Any, Self

from aiohttp import ClientSession
from pydantic import BaseModel, ValidationError

from .auth import URL, EnedisAuth
from .const import DAILY_CONSUM, DAILY_PROD, DETAIL_CONSUM, DETAIL_PROD
from .exceptions import EnedisException, LimitReached, PayloadError
from .formats import (
    _consumption_contract,
    address_from_2026,
    contract_from_2026,
    identity_from_2026,
    offpeak_hours_text,
)
from .types import (
    AccessResponse,
    Contract,
    CustomerResponse,
    DataCollect,
    EcowattDay,
    EcowattMapping,
    EcowattResponse,
    EnergyOffer,
    EnergyProvider,
    IdentityResponse,
    Pdl,
    Prices,
    Service,
    ServiceName,
    TempoDays,
    TempoMapping,
    TempoResponse,
    UsagePoint,
    UsageStats,
)
from .tz import as_local, get_local_timezone, local_now

logger = logging.getLogger(__name__)

# Old gateway service names -> v2 paths (``{pdl}`` is the usage point id).
SERVICE_PATHS: dict[str, str] = {
    "addresses": "/enedis/address/{pdl}",
    "contact": "/enedis/contact/{pdl}",
    "contracts": "/enedis/contract/{pdl}",
    "identity": "/enedis/customer/{pdl}",
    "daily_consumption": "/enedis/consumption/daily/{pdl}",
    "consumption_load_curve": "/enedis/consumption/detail/{pdl}",
    "daily_production": "/enedis/production/daily/{pdl}",
    "production_load_curve": "/enedis/production/detail/{pdl}",
    "daily_consumption_max_power": "/enedis/power/{pdl}",
}

# Load curves over any range (max 2 years): the gateway splits them into the
# 7-day chunks Enedis accepts and caches every day.
DETAIL_BATCH_PATHS: dict[str, str] = {
    "consumption_load_curve": "/enedis/consumption/detail/batch/{pdl}",
    "production_load_curve": "/enedis/production/detail/batch/{pdl}",
}

# Longest range accepted by /ecowatt/history.
ECOWATT_MAX_DAYS = 365

# Tempo days granted per season (1 September -> 31 August); blue gets the rest.
TEMPO_WHITE_DAYS = 43
TEMPO_RED_DAYS = 22


def _pdl_path(template: str, pdl: str) -> str:
    """Return the path of ``pdl``, refusing anything but digits.

    Other characters (``../``, ``?``, ``#``) would reach another API route
    with the token of the account.
    """
    if not re.fullmatch(r"[0-9]+", str(pdl)):
        raise EnedisException("Invalid PDL: only digits are expected.")
    return template.format(pdl=pdl)


def _validate[ModelT: BaseModel](model: type[ModelT], raw: Any) -> ModelT:
    """Validate ``raw`` against ``model``, wrapping schema errors.

    Keeps every parsing failure inside the :class:`EnedisException` hierarchy so
    consumers of the library only ever have to catch ``EnedisException``.
    """
    try:
        return model.model_validate(raw)
    except ValidationError as error:
        raise PayloadError(
            f"Unexpected {model.__name__} payload from MyElectricalData: {error}"
        ) from error


def _validate_items[ModelT: BaseModel](model: type[ModelT], raw: Any) -> list[ModelT]:
    """Validate each item of a list payload, skipping (and logging) invalid ones.

    One malformed entry of a catalogue must not hide all the others.
    """
    items: list[ModelT] = []
    for item in raw if isinstance(raw, list) else []:
        try:
            items.append(model.model_validate(item))
        except ValidationError as error:
            logger.debug("Skipping unexpected %s: %s", model.__name__, error)
    return items


class Enedis:
    """Enedis API.

    Usable as an async context manager: a session created by the library is
    closed on exit, a session given by the caller is left open::

        async with Enedis(client_id, client_secret) as api:
            await api.async_get_pdls()
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        session: ClientSession | None = None,
        timeout: int = 30,
        base_url: str = URL,
        max_retries: int = 0,
        max_wait: float = 60.0,
    ) -> None:
        """Initialize.

        client_id / client_secret: the OAuth 2.0 credentials shown in the
            "Mon compte" page of MyElectricalData.
        max_retries / max_wait: retries of throttled requests and the longest
            wait (seconds) accepted between them, see :class:`EnedisAuth`.
        """

        self._owns_session = session is None
        session = ClientSession() if session is None else session
        self.auth = EnedisAuth(
            session,
            client_id,
            client_secret,
            timeout,
            base_url,
            max_retries=max_retries,
            max_wait=max_wait,
        )
        self.async_request = self.auth.async_request
        # Off-peak ranges of the last contract read, whatever its PDL. Kept
        # for backward compatibility: prefer the per-PDL ``_offpeaks``.
        self.offpeaks: list[tuple[str, str]] = []
        self._offpeaks: dict[str, list[tuple[str, str]]] = {}
        self._pdls: list[Pdl] | None = None
        self.last_access: date | None = None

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

    async def async_fetch_datas(
        self,
        service: Service | ServiceName,
        pdl: str,
        start: dt | None = None,
        end: dt | None = None,
        use_cache: bool = True,
    ) -> Any:
        """Retrieve data from service.

        ``end`` is excluded, like Enedis: end=today returns data up to yesterday.
        ``use_cache=False`` bypasses the gateway cache and counts against the
        daily no-cache quota.
        """

        if service == ServiceName.VALID_ACCESS:
            return (await self.async_valid_access(pdl)).model_dump()
        if (template := SERVICE_PATHS.get(service)) is None:
            raise EnedisException(f"Unknown service: {service}")
        path = _pdl_path(template, pdl)

        self.last_access = local_now()
        params: dict[str, str] = {"use_cache": "true" if use_cache else "false"}
        if start and end:
            params["start"] = start.strftime("%Y-%m-%d")
            params["end"] = end.strftime("%Y-%m-%d")
        return await self.async_request(path=path, params=params)

    async def async_get_pdls(self) -> list[Pdl]:
        """Return the delivery points (PDL) registered on the account."""
        data = await self.async_request(path="/pdl")
        if not isinstance(data, list):
            raise PayloadError(
                "Unexpected PDL list from MyElectricalData: "
                f"expected a list, got {type(data).__name__}"
            )
        self._pdls = _validate_items(Pdl, data)
        return self._pdls

    async def _async_find_pdl(self, pdl: str) -> Pdl | None:
        """PDL ``pdl`` of the account, from the last list read if any."""
        pdls = self._pdls if self._pdls is not None else await self.async_get_pdls()
        return next((item for item in pdls if item.usage_point_id == pdl), None)

    async def async_get_usage_stats(self) -> UsageStats:
        """Return the daily API quotas of the account and their current usage."""
        return _validate(
            UsageStats, await self.async_request(path="/accounts/usage-stats")
        )

    async def async_valid_access(self, pdl: str) -> AccessResponse:
        """Return valid access.

        The v2 API has no ``valid_access`` endpoint: access is valid when the
        PDL is registered and active on the account. Quota refusals are raised
        as :class:`ThrottlingError` by the data calls themselves.
        """
        self.last_access = local_now()
        for item in await self.async_get_pdls():
            if item.usage_point_id == pdl:
                active = item.is_active is True
                return AccessResponse(
                    valid=active,
                    information=item.name
                    if active
                    else "PDL is disabled on MyElectricalData",
                )
        return AccessResponse(
            valid=False, information="PDL not registered on MyElectricalData"
        )

    async def async_has_access(self, pdl: str) -> bool:
        """Check valid access."""
        access = await self.async_valid_access(pdl)
        return access.valid is True

    async def async_get_contract(self, pdl: str) -> Contract | None:
        """Return contract information.

        When Enedis gives no off-peak hours (``comptage`` unavailable), they
        are taken from the PDL settings of the MyElectricalData account.
        """
        contract: Contract | None = None
        contracts = await self.async_get_contracts(pdl)
        for usage_point in contracts.customer.usage_points:
            if usage_point.usage_point.usage_point_id == pdl:
                contract = usage_point.contracts
        if contract is not None and not contract.offpeak_hours:
            contract.offpeak_hours = await self._async_pdl_offpeak_hours(pdl)
        if contract is not None:
            self._offpeaks[pdl] = contract.offpeak_intervals
            if self._offpeaks[pdl]:
                self.offpeaks = self._offpeaks[pdl]
        return contract

    async def _async_pdl_offpeak_hours(self, pdl: str) -> str | None:
        """Off-peak hours set on the PDL of the MyElectricalData account."""
        try:
            item = await self._async_find_pdl(pdl)
        except EnedisException as error:
            logger.debug("Could not read the PDL settings: %s", error)
            return None
        return offpeak_hours_text(item.offpeak_hours) if item is not None else None

    async def async_get_contact(self, pdl: str) -> dict[str, Any]:
        """Return the contact data of the customer of ``pdl``.

        No schema is known for it: the gateway payload is returned as is. A
        Data Connect 2026 list of contract situations gives the consumption
        one.
        """
        raw = await self.async_fetch_datas(ServiceName.CONTACT, pdl)
        if isinstance(raw, list) and any(isinstance(item, dict) for item in raw):
            raw = _consumption_contract(raw)
        if not isinstance(raw, dict):
            raise PayloadError(
                "Unexpected contact payload from MyElectricalData: "
                f"expected a mapping, got {type(raw).__name__}"
            )
        return raw

    async def async_get_contracts(self, pdl: str) -> CustomerResponse:
        """Return all contracts information."""
        return _validate(
            CustomerResponse,
            contract_from_2026(await self.async_fetch_datas("contracts", pdl), pdl),
        )

    async def async_get_address(self, pdl: str) -> UsagePoint | None:
        """Return address information."""
        address: UsagePoint | None = None
        addresses = await self.async_get_addresses(pdl)
        for usage_point in addresses.customer.usage_points:
            if usage_point.usage_point.usage_point_id == pdl:
                address = usage_point.usage_point
        return address

    async def async_get_addresses(self, pdl: str) -> CustomerResponse:
        """Return all addresses information."""
        return _validate(
            CustomerResponse,
            address_from_2026(await self.async_fetch_datas("addresses", pdl), pdl),
        )

    async def async_get_tempo(
        self, start: dt | None = None, end: dt | None = None
    ) -> TempoMapping:
        """Return the Tempo colour per day (defaults to today and tomorrow)."""
        today = local_now().date()
        first = start.date() if start else today
        last = end.date() if end else today + timedelta(days=1)
        return await self._async_tempo_calendar(first, last)

    async def _async_tempo_calendar(self, first: date, last: date) -> TempoMapping:
        """Tempo colours from ``first`` to ``last`` included.

        The gateway filters on the day stored as a UTC timestamp (the 12th is
        2026-12-11T23:00Z), which drops the first requested day: widen the
        query by one day on each side and filter on the returned date.
        """
        raw = await self.async_request(
            path="/tempo/days",
            params={
                "start_date": (first - timedelta(days=1)).isoformat(),
                "end_date": (last + timedelta(days=1)).isoformat(),
            },
        )
        try:
            return TempoResponse.validate_python(
                {
                    day["date"]: day["color"]
                    for day in raw
                    if first.isoformat() <= str(day["date"]) <= last.isoformat()
                }
            )
        except (KeyError, TypeError, ValidationError) as error:
            logger.debug("Unexpected tempo payload: %s (%s)", raw, error)
            return {}

    async def async_get_tempo_days(self) -> TempoDays | None:
        """Tempo days remaining per colour in the current season.

        Computed from the season calendar (1 September -> 31 August): 22 red,
        43 white and every other day blue.
        """
        today = local_now().date()
        year = today.year if today.month >= 9 else today.year - 1
        season_start, season_end = date(year, 9, 1), date(year + 1, 8, 31)
        try:
            used = await self._async_tempo_calendar(season_start, season_end)
        except EnedisException as error:
            logger.debug("Could not read the tempo calendar: %s", error)
            return None
        if not used:
            return None
        colors = list(used.values())
        blue_days = (season_end - season_start).days + 1 - TEMPO_WHITE_DAYS
        blue_days -= TEMPO_RED_DAYS
        return TempoDays(
            blue=max(blue_days - colors.count("blue"), 0),
            white=max(TEMPO_WHITE_DAYS - colors.count("white"), 0),
            red=max(TEMPO_RED_DAYS - colors.count("red"), 0),
        )

    async def async_get_providers(self) -> list[EnergyProvider]:
        """Return the energy providers of the MyElectricalData offers catalogue."""
        raw = await self.async_request(path="/energy/providers")
        return _validate_items(EnergyProvider, raw)

    async def async_get_provider(self, provider: str) -> EnergyProvider | None:
        """Return the provider whose name (case ignored) or id is ``provider``."""
        return next(
            (
                item
                for item in await self.async_get_providers()
                if provider in (item.id, item.name)
                or item.name.lower() == provider.lower()
            ),
            None,
        )

    async def async_get_offers(
        self,
        provider: str | None = None,
        offer_type: str | None = None,
        power_kva: int | None = None,
        name: str | None = None,
        include_history: bool = False,
    ) -> list[EnergyOffer]:
        """Return the offers of the catalogue, optionally filtered.

        provider: provider name (case ignored) or id; all providers if None.
        offer_type: ``BASE``, ``HC_HP``, ``TEMPO``, ``BASE_WEEKEND``...
        power_kva: subscribed power, the subscription price depends on it.
        name: offer name, case ignored (``"Tarif Bleu"``).
        include_history: also return expired offers (inactive ones otherwise
            filtered out).
        """
        params: dict[str, str] = {}
        if provider is not None:
            if (found := await self.async_get_provider(provider)) is None:
                logger.debug("Energy provider %s not found", provider)
                return []
            params["provider_id"] = found.id
        if include_history:
            params["include_history"] = "true"

        raw = await self.async_request(path="/energy/offers", params=params)
        return [
            offer
            for offer in _validate_items(EnergyOffer, raw)
            if (include_history or offer.is_active)
            and (offer_type is None or offer.offer_type == offer_type.upper())
            and (power_kva is None or offer.power_kva == power_kva)
            and (name is None or (offer.name or "").lower() == name.lower())
        ]

    async def async_get_offer(self, offer_id: str) -> EnergyOffer | None:
        """Return the offer of the catalogue with the id ``offer_id``.

        Looked up among the current offers first, then in the history (much
        larger) for an offer that is no longer sold.
        """
        for include_history in (False, True):
            offers = await self.async_get_offers(include_history=include_history)
            if offer := next((item for item in offers if item.id == offer_id), None):
                return offer
        return None

    async def async_get_selected_offer(self, pdl: str) -> EnergyOffer | None:
        """Return the offer selected for ``pdl`` on the MyElectricalData account.

        ``None`` when no offer is selected or it is not in the catalogue.
        """
        item = await self._async_find_pdl(pdl)
        offer_id = item.selected_offer_id if item is not None else None
        if not offer_id:
            return None
        if (offer := await self.async_get_offer(offer_id)) is None:
            logger.debug("Selected offer %s not found in the catalogue", offer_id)
        return offer

    async def async_get_offer_prices(
        self,
        provider: str,
        offer_type: str,
        power_kva: int | None = None,
        name: str | None = None,
    ) -> Prices | None:
        """Return the prices of the first matching offer, see :meth:`async_get_offers`.

        With ``power_kva`` the monthly subscription is included; without it
        only the kWh prices are returned (the subscription depends on it).
        """
        for offer in await self.async_get_offers(provider, offer_type, power_kva, name):
            if (prices := offer.to_prices()) is not None:
                if power_kva is None:
                    prices.subscription = None
                return prices
        logger.debug("No %s offer found for %s", offer_type, provider)
        return None

    async def async_get_tempo_prices(
        self, provider: str = "EDF", power_kva: int | None = None
    ) -> Prices | None:
        """Return Tempo prices as a :class:`Prices` model, one value per colour.

        Taken from the current Tempo offer of ``provider`` in the
        MyElectricalData offers catalogue (kWh prices do not depend on the
        subscribed power; the subscription is included with ``power_kva``).
        """
        return await self.async_get_offer_prices(provider, "TEMPO", power_kva)

    async def async_get_ecowatt(
        self, start: dt | None = None, end: dt | None = None
    ) -> EcowattMapping:
        """Return Ecowatt information, one entry per local day.

        Defaults to today and tomorrow. RTE publishes up to 4 days ahead.
        """
        local_timezone = get_local_timezone()
        today = local_now().date()
        first = start.date() if start else today
        last = end.date() if end else today + timedelta(days=1)
        first = max(first, last - timedelta(days=ECOWATT_MAX_DAYS - 2))
        # ``periode`` is the local midnight stored in UTC (2026-12-12T23:00:00
        # for the 13th): widen the query by one day on each side.
        raw = await self.async_request(
            path="/ecowatt/history",
            params={
                "start_date": (first - timedelta(days=1)).isoformat(),
                "end_date": (last + timedelta(days=1)).isoformat(),
            },
        )
        try:
            mapping: dict[str, EcowattDay] = {}
            for signal in raw:
                periode = dt.fromisoformat(str(signal["periode"]))
                if periode.tzinfo is None:
                    periode = periode.replace(tzinfo=UTC)
                day = periode.astimezone(local_timezone).date()
                if not first <= day <= last:
                    continue
                mapping[day.isoformat()] = EcowattDay(
                    value=signal["dvalue"],
                    message=signal.get("message") or "",
                    detail={
                        f"{day.isoformat()} {hour:02d}:00:00": value
                        for hour, value in enumerate(signal.get("values") or [])
                    },
                )
            return EcowattResponse.validate_python(mapping)
        except (KeyError, TypeError, ValueError, ValidationError) as error:
            logger.debug("Unexpected ecowatt payload: %s (%s)", raw, error)
            return {}

    async def async_get_offpeaks(self, pdl: str) -> list[tuple[str, str]]:
        """Off-peak ranges of the contract of ``pdl`` (read once)."""
        if pdl not in self._offpeaks:
            await self.async_get_contract(pdl)
        return self._offpeaks.get(pdl, [])

    async def async_has_offpeak(self, pdl: str) -> bool:
        """Has offpeak hours."""
        return len(await self.async_get_offpeaks(pdl)) > 0

    async def async_check_offpeak(self, pdl: str, start: dt) -> bool:
        """Return offpeak status."""
        if offpeaks := await self.async_get_offpeaks(pdl):
            # Off-peak windows are defined in local wall-clock time, so a
            # start given in another timezone must be converted first.
            local_timezone = get_local_timezone()
            start_time = as_local(start).astimezone(local_timezone).time()
            for range_time in offpeaks:
                starting = (
                    dt.strptime(range_time[0], "%HH%M")
                    .replace(tzinfo=local_timezone)
                    .time()
                )
                ending = (
                    dt.strptime(range_time[1], "%HH%M")
                    .replace(tzinfo=local_timezone)
                    .time()
                )
                if starting < start_time <= ending or (
                    # A range crossing midnight (22H00-06H00).
                    ending < starting
                    and (start_time > starting or start_time <= ending)
                ):
                    return True
        return False

    async def async_get_identity(self, pdl: str) -> IdentityResponse:
        """Get identity."""
        return _validate(
            IdentityResponse,
            identity_from_2026(await self.async_fetch_datas("identity", pdl)),
        )

    async def async_get_daily_consumption(
        self, pdl: str, start: dt, end: dt
    ) -> DataCollect:
        """Get daily consumption."""
        return _validate(
            DataCollect, await self.async_fetch_datas(DAILY_CONSUM, pdl, start, end)
        )

    async def async_get_daily_production(
        self, pdl: str, start: dt, end: dt
    ) -> DataCollect:
        """Get daily production."""
        return _validate(
            DataCollect, await self.async_fetch_datas(DAILY_PROD, pdl, start, end)
        )

    async def async_get_details_consumption(
        self, pdl: str, start: dt, end: dt
    ) -> DataCollect | None:
        """Get consumption load curve (max 2 years)."""
        return await self._async_get_details(DETAIL_CONSUM, pdl, start, end)

    async def async_get_details_production(
        self, pdl: str, start: dt, end: dt
    ) -> DataCollect | None:
        """Get production load curve (max 2 years)."""
        return await self._async_get_details(DETAIL_PROD, pdl, start, end)

    async def async_get_max_power(self, pdl: str, start: dt, end: dt) -> DataCollect:
        """Get consumption max power."""
        return _validate(
            DataCollect,
            await self.async_fetch_datas(
                "daily_consumption_max_power", pdl, start, end
            ),
        )

    async def _async_get_details(
        self, service: Service | ServiceName, pdl: str, start: dt, end: dt
    ) -> DataCollect | None:
        """Fetch a load curve over the whole range in one call (max 2 years).

        The gateway splits the range into the 7-day chunks Enedis accepts and
        caches each day. When it hits a quota midway it still answers with the
        days it has (``PARTIAL_DATA``).
        """
        path = _pdl_path(DETAIL_BATCH_PATHS[service], pdl)
        self.last_access = local_now()
        try:
            raw = await self.async_request(
                path=path,
                params={
                    "start": start.strftime("%Y-%m-%d"),
                    "end": end.strftime("%Y-%m-%d"),
                    "use_cache": "true",
                },
            )
        except LimitReached:
            # Let the caller back off (ThrottlingError.next_access_time).
            raise
        except EnedisException as error:
            logger.error(error)
            return None

        data = _validate(DataCollect, raw)
        return data if data.meter_reading.interval_reading else None

    @staticmethod
    def date_range(start: dt, end: dt, intv: int) -> Generator[tuple[dt, dt], dt, None]:
        """Return range by interval date."""
        diff = (
            (end - start).days // intv
            if (end - start).days % intv == 0
            else ((end - start).days // intv) + 1
        )
        for i in range(1, diff):
            s_end = start + timedelta(days=intv)
            yield (start, s_end)
            start = s_end
        yield (start, end)

    async def async_close(self) -> None:
        """Close the session."""
        if self.auth.session:
            await self.auth.session.close()
