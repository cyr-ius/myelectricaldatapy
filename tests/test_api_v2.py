"""Tests for the mapping of the library calls onto the v2 API."""

from __future__ import annotations

from datetime import UTC, datetime as dt
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from freezegun import freeze_time
import pytest

from myelectricaldatapy import Enedis, EnedisException, tz
from myelectricaldatapy.auth import EnedisAuth

from .consts import CLIENT_ID, CLIENT_SECRET, PDL


def _routes(**responses: Any) -> AsyncMock:
    """Mock ``EnedisAuth.async_request`` answering by path."""

    async def request(path: str, method: str = "get", **kwargs: Any) -> Any:
        return responses[path]

    return AsyncMock(side_effect=request)


@pytest.fixture(name="api")
def fixture_api(session) -> Enedis:
    return Enedis(CLIENT_ID, CLIENT_SECRET, session=session)


async def test_fetch_datas_maps_service_to_v2_path(api: Enedis) -> None:
    """Old service names are routed to ``/enedis/...`` with query dates."""
    mock = _routes(**{f"/enedis/consumption/daily/{PDL}": {"meter_reading": {}}})
    with patch.object(EnedisAuth, "async_request", mock):
        api.async_request = mock
        await api.async_fetch_datas(
            "daily_consumption",
            PDL,
            dt(2026, 12, 1, tzinfo=UTC),
            dt(2026, 12, 8, tzinfo=UTC),
        )

    mock.assert_awaited_once_with(
        path=f"/enedis/consumption/daily/{PDL}",
        params={"use_cache": "true", "start": "2026-12-01", "end": "2026-12-08"},
    )


async def test_fetch_datas_unknown_service(api: Enedis) -> None:
    with pytest.raises(EnedisException):
        await api.async_fetch_datas("unknown", PDL)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("pdls", "valid"),
    [
        ([{"usage_point_id": PDL, "name": "Maison", "is_active": True}], True),
        ([{"usage_point_id": PDL, "is_active": False}], False),
        ([{"usage_point_id": "99999999999999"}], False),
    ],
)
async def test_valid_access_from_pdl_list(api: Enedis, pdls, valid) -> None:
    api.async_request = _routes(**{"/pdl": pdls})
    access = await api.async_valid_access(PDL)
    assert access.valid is valid
    assert await api.async_has_access(PDL) is valid


@freeze_time("2026-12-12")
async def test_tempo_calendar(api: Enedis) -> None:
    mock = _routes(
        **{
            "/tempo/days": [
                {"date": "2026-12-11", "color": "BLUE", "updated_at": None},
                {"date": "2026-12-12", "color": "RED", "updated_at": None},
                {"date": "2026-12-13", "color": "WHITE", "updated_at": None},
                {"date": "2026-12-14", "color": "BLUE", "updated_at": None},
            ]
        }
    )
    api.async_request = mock
    # The query is widened by a day on each side; the extra days are dropped.
    assert await api.async_get_tempo() == {"2026-12-12": "red", "2026-12-13": "white"}
    assert mock.await_args.kwargs["params"] == {
        "start_date": "2026-12-11",
        "end_date": "2026-12-14",
    }


@freeze_time("2026-12-12")
async def test_tempo_remaining_days(api: Enedis) -> None:
    days = [{"date": f"2026-09-{d:02d}", "color": "BLUE"} for d in range(1, 31)]
    days += [{"date": "2026-12-01", "color": "WHITE"}]
    days += [{"date": f"2026-12-0{d}", "color": "RED"} for d in (2, 3)]
    mock = _routes(**{"/tempo/days": days})
    api.async_request = mock

    remaining = await api.async_get_tempo_days()

    # Season 2026-09-01 -> 2027-08-31: 365 days, 300 blue.
    assert (remaining.blue, remaining.white, remaining.red) == (270, 42, 20)
    assert mock.await_args.kwargs["params"] == {
        "start_date": "2026-08-31",
        "end_date": "2027-09-01",
    }


async def test_tempo_prices_from_offers(api: Enedis) -> None:
    api.async_request = _routes(
        **{
            "/energy/providers": [
                {"id": "p1", "name": "Other"},
                {"id": "p2", "name": "EDF"},
            ],
            "/energy/offers": [
                {"offer_type": "BASE", "base_price": 0.2},
                {
                    "offer_type": "TEMPO",
                    "is_active": True,
                    "tempo_blue_hc": 0.1325,
                    "tempo_blue_hp": 0.1612,
                    "tempo_white_hc": 0.1499,
                    "tempo_white_hp": 0.1871,
                    "tempo_red_hc": 0.1575,
                    "tempo_red_hp": "0.7060",
                },
            ],
        }
    )
    prices = await api.async_get_tempo_prices()
    assert prices.standard.blue == 0.1612
    assert prices.standard.red == 0.706
    assert prices.offpeak.white == 0.1499


async def test_tempo_prices_without_provider(api: Enedis) -> None:
    api.async_request = _routes(**{"/energy/providers": []})
    assert await api.async_get_tempo_prices() is None


@freeze_time("2026-12-12 12:00:00")
async def test_ecowatt_history_in_local_days(api: Enedis, monkeypatch) -> None:
    """``periode`` is the local midnight in UTC: it is mapped to the local day."""
    monkeypatch.setattr(tz, "_override_timezone", ZoneInfo("Europe/Paris"))

    def signal(periode: str, dvalue: int) -> dict:
        return {
            "periode": periode,
            "dvalue": dvalue,
            "message": "Pas d'alerte",
            "values": [1] * 23 + [dvalue],
        }

    mock = _routes(
        **{
            "/ecowatt/history": [
                signal("2026-12-10T23:00:00", 1),
                signal("2026-12-11T23:00:00", 2),
                signal("2026-12-12T23:00:00", 3),
                signal("2026-12-13T23:00:00", 1),
            ]
        }
    )
    api.async_request = mock

    result = await api.async_get_ecowatt()

    assert list(result) == ["2026-12-12", "2026-12-13"]
    assert result["2026-12-12"].value == 2
    assert result["2026-12-13"].detail["2026-12-13 23:00:00"] == 3
    assert mock.await_args.kwargs["params"] == {
        "start_date": "2026-12-11",
        "end_date": "2026-12-14",
    }


# Shapes of real v2 answers (Data Connect 2026), values made up.
CONTRACT_2026 = {
    "situation_contrat": [
        {
            "usage_point_id": "3100000000",
            "contract_start": "2024-05-07T00:00:00+0200",
            "contract_type": "Contrat GRD-F",
            "contractor": "M JEAN DUPONT",
            "distribution_tariff": "Tarif BT<=36kVA Courte Utilisation",
            "subscribed_power": {"unit": "kVA", "value": "9"},
            "segment": "C5",
        }
    ],
    "synthese_contrat": {
        "segments": [{"segment": "C5"}],
        "consumption_last_activation_date": "2006-05-24T00:00:00+0200",
        "services_level": "Communicant (ouvert aux services)",
    },
    "comptage": {"relais": {"plageHeuresCreuses": "HC (22H00-6H00)"}},
}


async def test_contract_from_2026(api: Enedis) -> None:
    api.async_request = _routes(**{f"/enedis/contract/{PDL}": CONTRACT_2026})

    contract = await api.async_get_contract(PDL)

    assert contract.segment == "C5"
    assert contract.subscribed_power == "9 kVA"
    assert contract.last_activation_date == "2006-05-24"
    assert contract.offpeak_hours == "HC (22H00-06H00)"
    assert api.offpeaks == [("22H00", "06H00")]


async def test_contract_offpeak_falls_back_to_pdl_settings(
    api: Enedis, monkeypatch
) -> None:
    """Without ``comptage`` the off-peak hours come from the account PDL."""
    monkeypatch.setattr(tz, "_override_timezone", ZoneInfo("Europe/Paris"))
    api.async_request = _routes(
        **{
            f"/enedis/contract/{PDL}": {**CONTRACT_2026, "comptage": None},
            "/pdl": [
                {"usage_point_id": PDL, "offpeak_hours": ["01:30-08:00", "12:30-14:00"]}
            ],
        }
    )

    contract = await api.async_get_contract(PDL)

    assert contract.offpeak_hours == "HC (01H30-08H00;12H30-14H00)"
    assert await api.async_check_offpeak(
        PDL, dt(2026, 12, 12, 13, 0, tzinfo=ZoneInfo("Europe/Paris"))
    )


@pytest.mark.parametrize(
    ("postal_code_city", "postal_code", "city"),
    [
        ("72210 LA SUZE SUR SARTHE", "72210", "LA SUZE SUR SARTHE"),
        ("72210", "72210", None),
    ],
)
async def test_address_from_2026(
    api: Enedis, postal_code_city, postal_code, city
) -> None:
    api.async_request = _routes(
        **{
            f"/enedis/address/{PDL}": {
                "address": {
                    "number_street_name": "1 RUE DES LILAS",
                    "postal_code_city": postal_code_city,
                    "insee_code": "72000",
                }
            }
        }
    )

    address = await api.async_get_address(PDL)

    assert address.usage_point_id == PDL
    assert address.usage_point_addresses.street == "1 RUE DES LILAS"
    assert address.usage_point_addresses.postal_code == postal_code
    assert address.usage_point_addresses.city == city


async def test_identity_from_2026(api: Enedis) -> None:
    situation = {
        **CONTRACT_2026["situation_contrat"][0],
        "person": {"title": "M", "lastname": "DUPONT", "firstname": "JEAN"},
        "contact_data": {"email": "jean@example.org"},
    }
    api.async_request = _routes(**{f"/enedis/customer/{PDL}": [situation]})

    identity = await api.async_get_identity(PDL)

    assert identity.identity.natural_person.lastname == "DUPONT"
    assert identity.contact_data == {"email": "jean@example.org"}


async def test_measure_2026_power(api: Enedis) -> None:
    api.async_request = _routes(
        **{
            f"/enedis/power/{PDL}": {
                "idPrm": PDL,
                "periode": {"dateDebut": "2026-12-09", "dateFin": "2026-12-12"},
                "grandeur": [
                    {
                        "grandeurMetier": "CONS",
                        "grandeurPhysique": "PMA",
                        "unite": "VA",
                        "points": [{"v": "10250", "d": "2026-12-09 06:22:50"}],
                    }
                ],
                "pas": "P1D",
            }
        }
    )

    power = await api.async_get_max_power(
        PDL, dt(2026, 12, 9, tzinfo=UTC), dt(2026, 12, 12, tzinfo=UTC)
    )

    assert power.meter_reading.reading_type.unit == "VA"
    assert power.meter_reading.interval_reading[0].value == "10250"
