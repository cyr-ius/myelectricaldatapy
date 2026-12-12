"""Public type definitions for myelectricaldatapy.

These ``pydantic`` models and ``Literal`` aliases describe the data accepted and
returned by :class:`~myelectricaldatapy.EnedisByPDL` and
:class:`~myelectricaldatapy.Enedis`. They are re-exported from the package root
so consumers can annotate their own code and let ``pydantic`` validate the
payloads coming from the API::

    from myelectricaldatapy import Prices, DataCollect
"""

from datetime import date
from enum import IntFlag
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from .formats import measure_from_2026

# type Subscription = Literal["hphc", "tempo", "standard"]
type ProductionCollect = Literal["production_load_curve", "daily_production"]
type ConsumptionCollect = Literal["consumption_load_curve", "daily_consumption"]
type EnergyCollect = ProductionCollect | ConsumptionCollect
type Mode = Literal["consumption", "production"]


def _lower_tempo_label(value: Any) -> Any:
    """Normalize case before matching the ``blue``/``white``/``red`` literals.

    The RTE Tempo API returns the colour in upper case (``"BLUE"``, ...),
    which does not match the lower-case literal used throughout the package.
    """
    return value.lower() if isinstance(value, str) else value


type TempoLabels = Annotated[
    Literal["blue", "white", "red"], BeforeValidator(_lower_tempo_label)
]

type Service = (
    Literal[
        "addresses",
        "contact",
        "contracts",
        "daily_consumption_max_power",
        "identity",
        "valid_access",
    ]
    | EnergyCollect
)


class _ApiModel(BaseModel):
    """Base for models parsed from an API response.

    ``extra="allow"`` keeps unknown keys instead of raising, so an upstream
    schema change adding fields does not break parsing.
    """

    model_config = ConfigDict(extra="allow")


class _InputModel(BaseModel):
    """Base for mappings provided by the caller.

    ``extra="forbid"`` rejects unexpected keys, matching the strict validation
    the hand-written validators used to perform.
    """

    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- #
# Caller-provided mappings
# --------------------------------------------------------------------------- #
class StandardPrice(_InputModel):
    """Price mapping for a standard (single-rate) contract."""

    price: float


class TempoPrice(_InputModel):
    """Price mapping for a Tempo contract, one value per day colour."""

    blue: float
    white: float
    red: float


class Prices(BaseModel):
    """Prices for the ``standard`` and ``offpeak`` intervals.

    ``subscription`` is the monthly subscription fee. It is spread over the
    days of each calendar month and added to the price of every period, so a
    full month adds exactly this amount to the cumulative price.
    """

    model_config = ConfigDict(extra="forbid")

    standard: StandardPrice | TempoPrice
    offpeak: StandardPrice | TempoPrice | None = None
    subscription: Annotated[float, Field(ge=0)] | None = None

    @model_validator(mode="after")
    def _consistent_format(self) -> "Prices":
        """``standard`` and ``offpeak`` must use the same price format."""
        if self.offpeak is not None and type(self.standard) is not type(self.offpeak):
            raise ValueError("'standard' and 'offpeak' must use the same price format")
        return self


class Cum(_InputModel):
    """Cumulative starting kwh or wh values for ``standard`` and ``offpeak`` intervals."""

    standard: float
    offpeak: float | None = None


# --------------------------------------------------------------------------- #
# API responses
# --------------------------------------------------------------------------- #
class AccessResponse(_ApiModel):
    """``valid_access`` payload."""

    valid: bool = False
    information: str | None = None
    consent_expiration_date: str | None = None
    call_number: int | None = None
    quota_reached: bool = False
    quota_limit: int | None = None
    quota_reset_at: str | None = None
    last_call: str | None = None
    ban: bool | None = None


class NaturalPerson(_ApiModel):
    """Natural person."""

    title: str
    firstname: str
    lastname: str


class Identity(_ApiModel):
    """Identity."""

    natural_person: NaturalPerson


class IdentityResponse(_ApiModel):
    """Identity payload (``/enedis/customer``).

    The v2 gateway serves the Enedis Data Connect 2026 identity as is (no v5
    conversion), so the legacy fields are optional and every other key is kept.
    """

    customer_id: int | str | None = None
    identity: Identity | None = None


class UsagePointAddress(_ApiModel):
    """Postal address of a usage point."""

    street: str | None = None
    locality: str | None = None
    postal_code: str | None = None
    insee_code: str | None = None
    city: str | None = None
    country: str | None = None
    geo_points: dict[str, Any] | None = None


class UsagePoint(_ApiModel):
    """A single usage point (delivery point / PDL)."""

    usage_point_id: str
    usage_point_status: str | None = None
    meter_type: str | None = None
    usage_point_addresses: UsagePointAddress | None = None


class Contract(_ApiModel):
    """Contract attached to a usage point."""

    segment: str | None = None
    subscribed_power: str | None = None
    last_activation_date: str | None = None
    distribution_tariff: str | None = None
    offpeak_hours: str | None = None
    contract_status: str | None = None
    last_distribution_tariff_change_date: str | None = None


class UsagePointWrapper(_ApiModel):
    """``usage_points[]`` entry bundling a usage point and its contract."""

    usage_point: UsagePoint
    contracts: Contract | None = None


class Customer(_ApiModel):
    """``customer`` envelope of the ``addresses`` / ``contracts`` payloads."""

    customer_id: str | None = None
    usage_points: list[UsagePointWrapper] = []


class CustomerResponse(_ApiModel):
    """Top-level ``addresses`` / ``contracts`` payload."""

    customer: Customer


class ReadingType(_ApiModel):
    measurement_kind: str | None = None
    measuring_period: str | None = None
    unit: str | None = None
    aggregate: str | None = None


class IntervalReading(_ApiModel):
    value: str
    date: str
    interval_length: str | None = None
    measure_type: str | None = None


class MeterReading(_ApiModel):
    usage_point_id: str | None = None
    start: str | None = None
    end: str | None = None
    quality: str | None = None
    reading_type: ReadingType | None = None
    interval_reading: list[IntervalReading] = []


class DataCollect(_ApiModel):
    """Measure payload: ``meter_reading.interval_reading[]``.

    Also accepts the Enedis Data Connect 2026 shape (``grandeur[].points[]``)
    served by the v2 gateway, converted on validation.
    """

    meter_reading: MeterReading

    @model_validator(mode="before")
    @classmethod
    def _from_2026(cls, data: Any) -> Any:
        return measure_from_2026(data)


class EcowattDay(_ApiModel):
    value: int
    message: str
    detail: dict[str, int] = {}


class TempoDays(_ApiModel):
    """Tempo days remaining per colour in the current season."""

    blue: int = 0
    white: int = 0
    red: int = 0


class UsageStats(_ApiModel):
    """Daily API quotas of the MyElectricalData account (reset at 00:00 UTC).

    Requests served from the gateway cache and those bypassing it
    (``use_cache=False``) are counted against two separate quotas.
    """

    cached_requests: int = 0
    no_cache_requests: int = 0
    cached_limit: int
    no_cache_limit: int
    date: date

    @property
    def cached_remaining(self) -> int:
        """Requests left today in the cached quota."""
        return max(self.cached_limit - self.cached_requests, 0)

    @property
    def no_cache_remaining(self) -> int:
        """Requests left today in the no-cache quota."""
        return max(self.no_cache_limit - self.no_cache_requests, 0)


class EnergyProvider(_ApiModel):
    """Energy provider of the MyElectricalData offers catalogue."""

    id: str
    name: str
    website: str | None = None
    logo_url: str | None = None


class EnergyOffer(_ApiModel):
    """Offer of the MyElectricalData catalogue (prices are TTC).

    ``subscription_price`` is the monthly fee in EUR, kWh prices are in
    EUR/kWh. The gateway sends numbers as strings (``"15.86000"``).
    """

    id: str
    provider_id: str | None = None
    name: str | None = None
    offer_type: str
    power_kva: int | None = None
    subscription_price: float | None = None
    base_price: float | None = None
    hc_price: float | None = None
    hp_price: float | None = None
    tempo_blue_hc: float | None = None
    tempo_blue_hp: float | None = None
    tempo_white_hc: float | None = None
    tempo_white_hp: float | None = None
    tempo_red_hc: float | None = None
    tempo_red_hp: float | None = None
    valid_from: str | None = None
    valid_to: str | None = None
    is_active: bool = True

    def to_prices(self) -> "Prices | None":
        """Return the offer as :class:`Prices`, with its monthly subscription.

        Only ``BASE``, ``HC_HP`` and ``TEMPO`` offers map onto the price
        model; other types (weekend, seasonal, EJP...) or an offer missing
        one of its prices give ``None``.
        """
        standard: StandardPrice | TempoPrice
        offpeak: StandardPrice | TempoPrice | None = None
        try:
            match self.offer_type:
                case "BASE":
                    standard = StandardPrice(price=self.base_price)  # type: ignore[arg-type]
                case "HC_HP":
                    standard = StandardPrice(price=self.hp_price)  # type: ignore[arg-type]
                    offpeak = StandardPrice(price=self.hc_price)  # type: ignore[arg-type]
                case "TEMPO":
                    standard = TempoPrice(
                        blue=self.tempo_blue_hp,  # type: ignore[arg-type]
                        white=self.tempo_white_hp,  # type: ignore[arg-type]
                        red=self.tempo_red_hp,  # type: ignore[arg-type]
                    )
                    offpeak = TempoPrice(
                        blue=self.tempo_blue_hc,  # type: ignore[arg-type]
                        white=self.tempo_white_hc,  # type: ignore[arg-type]
                        red=self.tempo_red_hc,  # type: ignore[arg-type]
                    )
                case _:
                    return None
            return Prices(
                standard=standard,
                offpeak=offpeak,
                subscription=self.subscription_price,
            )
        except ValidationError:
            return None


class Subscription(IntFlag):
    """Subscription."""

    STANDARD = 1
    HPHC = 2
    TEMPO = 4


def _check_iso_date(value: str) -> str:
    """Ensure a mapping key is a real, zero-padded ``YYYY-MM-DD`` calendar date."""
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"expected a YYYY-MM-DD date, got {value!r}") from error
    # fromisoformat also accepts basic and week forms (20240101, 2024-W01-1)
    if parsed.isoformat() != value:
        raise ValueError(f"expected a zero-padded YYYY-MM-DD date, got {value!r}")
    return value


type IsoDate = Annotated[str, AfterValidator(_check_iso_date)]

type EcowattMapping = dict[IsoDate, EcowattDay]
type TempoMapping = dict[IsoDate, TempoLabels]


# Adapters for the payloads that are plain mappings rather than objects.
EcowattResponse: TypeAdapter[EcowattMapping] = TypeAdapter(EcowattMapping)
TempoResponse: TypeAdapter[TempoMapping] = TypeAdapter(TempoMapping)


__all__ = [
    "AccessResponse",
    "ConsumptionCollect",
    "Contract",
    "Cum",
    "Customer",
    "CustomerResponse",
    "DataCollect",
    "EcowattDay",
    "EcowattMapping",
    "EcowattResponse",
    "EnergyCollect",
    "EnergyOffer",
    "EnergyProvider",
    "IdentityResponse",
    "IntervalReading",
    "IsoDate",
    "MeterReading",
    "Mode",
    "Prices",
    "ProductionCollect",
    "ReadingType",
    "Service",
    "StandardPrice",
    "Subscription",
    "TempoDays",
    "TempoLabels",
    "TempoMapping",
    "TempoPrice",
    "TempoResponse",
    "UsagePoint",
    "UsagePointAddress",
    "UsagePointWrapper",
]
