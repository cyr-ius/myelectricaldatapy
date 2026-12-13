"""Conversion of the Enedis Data Connect 2026 payloads served by the v2 gateway.

The v2 gateway answers in the Enedis Data Connect 2026 format when asked with
the ``X-MED-Format: 2026`` header. These helpers turn those payloads into the
shapes of the public models of this library (``DataCollect``,
``CustomerResponse``, ``IdentityResponse``), so consumers are not affected.

Payloads already in the legacy (v5) shape are returned unchanged.

Load curve timestamps: Enedis stamps the END of each interval, but the gateway
moves every load curve point back by its step, so the dates it serves are the
START of the interval (00:00 covers 00:00-00:30).
"""

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

FORMAT_HEADER = "X-MED-Format"
FORMAT_2026 = "2026"

# A self-consumption PRM carries two contracts: withdrawal (GRD-F, segment C*)
# and injection (GRD-A, segment P*, without subscribed power).
INJECTION_CONTRACT_TYPES = ("GRD-A",)

_HC_WRAPPER = re.compile(r"HC\s*\(([^)]+)\)", re.IGNORECASE)
_HC_RANGE = re.compile(r"(\d{1,2})[hH:](\d{2})\s*-\s*(\d{1,2})[hH:](\d{2})")
_POSTAL_CODE_CITY = re.compile(r"(\d{5})(?:\s+(.*))?$")


def is_measure_2026(payload: Any) -> bool:
    """Return True if ``payload`` is a 2026 measure (``grandeur[].points[]``)."""
    return isinstance(payload, dict) and isinstance(payload.get("grandeur"), list)


def measure_from_2026(payload: Any) -> Any:
    """2026 measure -> ``{"meter_reading": {...}}``; other payloads unchanged."""
    if not is_measure_2026(payload):
        return payload

    grandeurs = payload["grandeur"]
    grandeur = grandeurs[0] if grandeurs and isinstance(grandeurs[0], dict) else {}
    readings = []
    for point in grandeur.get("points") or []:
        reading = {"value": point.get("v"), "date": point.get("d")}
        if point.get("p"):
            reading["interval_length"] = point["p"]
        if point.get("n"):
            reading["measure_type"] = point["n"]
        readings.append(reading)

    periode = payload.get("periode") or {}
    return {
        "meter_reading": {
            "usage_point_id": payload.get("idPrm"),
            "start": periode.get("dateDebut"),
            "end": periode.get("dateFin"),
            "quality": payload.get("etapeMetier"),
            "reading_type": {
                "unit": grandeur.get("unite"),
                "measuring_period": payload.get("pas"),
                "measurement_kind": grandeur.get("grandeurPhysique"),
            },
            "interval_reading": readings,
        }
    }


def _is_injection(contract: dict[str, Any]) -> bool:
    contract_type = contract.get("contract_type") or ""
    return any(kind in contract_type for kind in INJECTION_CONTRACT_TYPES) or str(
        contract.get("segment") or ""
    ).startswith("P")


def _consumption_contract(situations: list[Any]) -> dict[str, Any]:
    """Withdrawal contract of the PRM, else the first one with a power."""
    contracts = [item for item in situations if isinstance(item, dict)]
    for contract in contracts:
        if not _is_injection(contract):
            return contract
    for contract in contracts:
        if contract.get("subscribed_power"):
            return contract
    return contracts[0] if contracts else {}


def _subscribed_power(power: Any) -> str | None:
    """``{"value": "12", "unit": "kVA"}``, ``"12 kVA"`` or ``12`` -> ``"12 kVA"``."""
    if isinstance(power, dict):
        unit = power.get("unit") or "kVA"
        power = power.get("value")
    else:
        unit = "kVA"
    if power is None or power == "":
        return None
    value = str(power).replace("kVA", "").strip()
    return f"{value} {unit}"


def _date(value: Any) -> str | None:
    """``"2018-08-31T00:00:00+0200"`` -> ``"2018-08-31"``."""
    return value[:10] if isinstance(value, str) and len(value) >= 10 else None


def _offpeak_strings(raw: Any) -> list[str]:
    """Return the strings of ``raw``, looking into nested lists and mappings."""
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, dict):
        raw = list(raw.values())
    if isinstance(raw, list | tuple):
        return [text for item in raw for text in _offpeak_strings(item)]
    return []


def offpeak_hours_text(raw: Any) -> str | None:
    """Normalize off-peak hours to ``"HC (22H00-06H00;...)"``.

    Enedis gives a free-form string (``"HC (22H00-6H00)"``), sometimes a
    mapping with one string per period; the gateway PDL settings hold a list
    (``["22:00-06:00"]``), ``{"default": "22h30-06h30"}`` or a mapping of
    lists (``{"ranges": ["00:54-06:54", "14:24-16:24"]}``). Unrecognized
    strings are kept as is.
    """
    if not raw:
        return None
    values = _offpeak_strings(raw)
    ranges: list[str] = []
    for value in values:
        wrapped = _HC_WRAPPER.search(value)
        content = wrapped.group(1) if wrapped else value
        for part in content.split(";"):
            if match := _HC_RANGE.search(part):
                start_h, start_m, end_h, end_m = match.groups()
                text = f"{start_h.zfill(2)}H{start_m}-{end_h.zfill(2)}H{end_m}"
                if text not in ranges:
                    ranges.append(text)
    if ranges:
        return f"HC ({';'.join(ranges)})"
    return values[0] if values else None


def contract_from_2026(payload: Any, usage_point_id: str) -> Any:
    """2026 aggregated contract -> ``{"customer": {"usage_points": [...]}}``.

    The gateway aggregates ``situation_contrat`` (list), ``synthese_contrat``
    and ``comptage`` (off-peak hours in ``relais.plageHeuresCreuses``).
    """
    if not isinstance(payload, dict) or "situation_contrat" not in payload:
        return payload

    situations = payload.get("situation_contrat") or []
    if isinstance(situations, dict):
        situations = [situations]
    consumption = _consumption_contract(situations)
    synthese = payload.get("synthese_contrat") or {}
    segments = synthese.get("segments") or []
    comptage = payload.get("comptage") or {}

    contracts: dict[str, Any] = {
        "segment": consumption.get("segment")
        or next(
            (item.get("segment") for item in segments if isinstance(item, dict)),
            None,
        ),
        "subscribed_power": _subscribed_power(consumption.get("subscribed_power")),
        "distribution_tariff": consumption.get("distribution_tariff"),
        "contract_type": consumption.get("contract_type"),
        "contract_start": _date(consumption.get("contract_start")),
        "last_activation_date": _date(
            synthese.get("consumption_last_activation_date")
            or synthese.get("generation_last_activation_date")
        ),
        "last_subscribed_power_change_date": _date(
            synthese.get("last_subscribed_power_change_date")
        ),
        "offpeak_hours": offpeak_hours_text(
            (comptage.get("relais") or {}).get("plageHeuresCreuses")
        ),
        "has_production": any(
            _is_injection(item) for item in situations if isinstance(item, dict)
        )
        or bool(synthese.get("generation_last_activation_date")),
    }
    return {
        "customer": {
            "usage_points": [
                {
                    "usage_point": {
                        "usage_point_id": usage_point_id,
                        "meter_type": synthese.get("services_level"),
                    },
                    "contracts": contracts,
                }
            ]
        }
    }


def address_from_2026(payload: Any, usage_point_id: str) -> Any:
    """2026 ``donnees_generales`` address -> ``{"customer": {"usage_points": [...]}}``.

    ``postal_code_city`` holds both the postal code and the city
    (``"59199 BRUILLE ST AMAND"``).
    """
    if not isinstance(payload, dict) or "address" not in payload:
        return payload

    address = payload.get("address") or {}
    postal_code_city = str(address.get("postal_code_city") or "").strip()
    match = _POSTAL_CODE_CITY.match(postal_code_city)
    return {
        "customer": {
            "usage_points": [
                {
                    "usage_point": {
                        "usage_point_id": usage_point_id,
                        "usage_point_addresses": {
                            "street": address.get("number_street_name"),
                            "postal_code": match.group(1) if match else None,
                            "city": (match.group(2) or None)
                            if match
                            else (postal_code_city or None),
                            "insee_code": address.get("insee_code"),
                            "country": "France",
                        },
                    }
                }
            ]
        }
    }


def identity_from_2026(payload: Any) -> Any:
    """2026 ``situation_contrat`` identity (``[{person, ...}]``) -> identity payload."""
    situations = [payload] if isinstance(payload, dict) else payload
    if not isinstance(situations, list) or not any(
        isinstance(item, dict) and "person" in item for item in situations
    ):
        return payload

    situation = _consumption_contract(
        [item for item in situations if isinstance(item, dict) and "person" in item]
    )
    person = situation.get("person") or {}
    return {
        "contractor": situation.get("contractor"),
        "identity": {
            "natural_person": {
                key: person.get(key) or "" for key in ("title", "firstname", "lastname")
            }
        },
        "contact_data": situation.get("contact_data"),
    }
