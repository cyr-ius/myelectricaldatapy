"""Tests for the mapping of the library calls onto the v2 API."""

from __future__ import annotations

from datetime import UTC, datetime as dt
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from freezegun import freeze_time
import pytest

from myelectricaldatapy import (
    DAILY_CONSUM,
    Contract,
    DataCollect,
    Enedis,
    EnedisException,
    EnergyOffer,
    PayloadError,
    Pdl,
    ServiceName,
    tz,
)
from myelectricaldatapy.api import SERVICE_PATHS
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


PROVIDERS = [
    {"id": "p1", "name": "Other"},
    {"id": "p2", "name": "EDF", "website": "https://www.edf.fr"},
]
TEMPO_OFFER = {
    "id": "o2",
    "provider_id": "p2",
    "name": "Tempo",
    "offer_type": "TEMPO",
    "power_kva": 9,
    "subscription_price": "16.21000",
    "is_active": True,
    "tempo_blue_hc": 0.1325,
    "tempo_blue_hp": 0.1612,
    "tempo_white_hc": 0.1499,
    "tempo_white_hp": 0.1871,
    "tempo_red_hc": 0.1575,
    "tempo_red_hp": "0.7060",
}
OFFERS = [
    {"offer_type": "BASE", "base_price": 0.2},  # malformed: no id, skipped
    {
        "id": "o1",
        "name": "Tarif Bleu",
        "offer_type": "BASE",
        "power_kva": 6,
        "subscription_price": "15.86000",
        "base_price": "0.19400",
    },
    {
        "id": "o3",
        "name": "Tarif Bleu",
        "offer_type": "HC_HP",
        "power_kva": 9,
        "subscription_price": "19.88000",
        "hc_price": "0.16500",
        "hp_price": "0.22310",
    },
    {**TEMPO_OFFER, "id": "o4", "power_kva": 6, "subscription_price": "12.00"},
    TEMPO_OFFER,
    {**TEMPO_OFFER, "id": "old", "is_active": False},
    {"id": "o5", "offer_type": "SEASONAL", "power_kva": 9},
]


async def test_usage_stats(api: Enedis) -> None:
    api.async_request = _routes(
        **{
            "/accounts/usage-stats": {
                "cached_requests": 12,
                "no_cache_requests": 60,
                "cached_limit": 500,
                "no_cache_limit": 50,
                "date": "2026-12-12",
            }
        }
    )
    stats = await api.async_get_usage_stats()
    assert (stats.cached_requests, stats.cached_limit) == (12, 500)
    assert stats.date.isoformat() == "2026-12-12"
    assert stats.cached_remaining == 488
    assert stats.no_cache_remaining == 0


async def test_usage_stats_unexpected_payload(api: Enedis) -> None:
    api.async_request = _routes(**{"/accounts/usage-stats": {"date": "x"}})
    with pytest.raises(EnedisException):
        await api.async_get_usage_stats()


async def test_providers(api: Enedis) -> None:
    api.async_request = _routes(**{"/energy/providers": PROVIDERS})
    providers = await api.async_get_providers()
    assert [provider.name for provider in providers] == ["Other", "EDF"]
    assert (await api.async_get_provider("edf")).id == "p2"
    assert (await api.async_get_provider("p1")).name == "Other"
    assert await api.async_get_provider("Unknown") is None


async def test_offers_filters(api: Enedis) -> None:
    mock = _routes(**{"/energy/providers": PROVIDERS, "/energy/offers": OFFERS})
    api.async_request = mock

    offers = await api.async_get_offers("EDF")
    assert mock.await_args.kwargs["params"] == {"provider_id": "p2"}
    assert [offer.id for offer in offers] == ["o1", "o3", "o4", "o2", "o5"]

    offers = await api.async_get_offers("EDF", "tempo", power_kva=9)
    assert [offer.id for offer in offers] == ["o2"]
    assert offers[0].subscription_price == 16.21

    offers = await api.async_get_offers(name="tarif bleu", offer_type="HC_HP")
    assert [offer.id for offer in offers] == ["o3"]

    offers = await api.async_get_offers(include_history=True)
    assert mock.await_args.kwargs["params"] == {"include_history": "true"}
    assert "old" in [offer.id for offer in offers]

    assert (await api.async_get_offer("old")).is_active is False
    assert await api.async_get_offers("Unknown") == []


async def test_offer_to_prices() -> None:
    offers = {item["id"]: EnergyOffer.model_validate(item) for item in OFFERS[1:]}

    base = offers["o1"].to_prices()
    assert (base.standard.price, base.offpeak, base.subscription) == (
        0.194,
        None,
        15.86,
    )

    hphc = offers["o3"].to_prices()
    assert (hphc.standard.price, hphc.offpeak.price) == (0.2231, 0.165)
    assert hphc.subscription == 19.88

    assert offers["o5"].to_prices() is None  # seasonal: not supported
    no_price = EnergyOffer(id="x", offer_type="BASE")
    assert no_price.to_prices() is None


async def test_offer_prices(api: Enedis) -> None:
    api.async_request = _routes(
        **{"/energy/providers": PROVIDERS, "/energy/offers": OFFERS}
    )
    prices = await api.async_get_offer_prices("EDF", "HC_HP", power_kva=9)
    assert prices.subscription == 19.88
    assert await api.async_get_offer_prices("EDF", "HC_HP", power_kva=36) is None


async def test_selected_offer(api: Enedis) -> None:
    """The offer selected on the PDL is looked up, then in the history."""
    calls: list[dict[str, str]] = []

    async def request(path: str, method: str = "get", **kwargs: Any) -> Any:
        if path == "/pdl":
            return [
                {"usage_point_id": PDL, "selected_offer_id": "old"},
                {"usage_point_id": "other"},
            ]
        calls.append(kwargs["params"])
        return OFFERS

    api.async_request = AsyncMock(side_effect=request)
    offer = await api.async_get_selected_offer(PDL)
    assert offer.id == "old"
    assert calls == [{}, {"include_history": "true"}]

    assert await api.async_get_selected_offer("other") is None


async def test_tempo_prices_from_offers(api: Enedis) -> None:
    api.async_request = _routes(
        **{"/energy/providers": PROVIDERS, "/energy/offers": OFFERS}
    )
    prices = await api.async_get_tempo_prices()
    assert prices.standard.blue == 0.1612
    assert prices.standard.red == 0.706
    assert prices.offpeak.white == 0.1499
    # The subscription depends on the power: only given with it.
    assert prices.subscription is None
    assert (await api.async_get_tempo_prices(power_kva=9)).subscription == 16.21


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


async def test_contract_offpeak_from_pdl_ranges_mapping(api: Enedis) -> None:
    """The gateway can wrap the PDL off-peak hours in ``{"ranges": [...]}``."""
    api.async_request = _routes(
        **{
            f"/enedis/contract/{PDL}": {**CONTRACT_2026, "comptage": None},
            "/pdl": [
                {
                    "usage_point_id": PDL,
                    "offpeak_hours": {"ranges": ["00:54-06:54", "14:24-16:24"]},
                }
            ],
        }
    )

    contract = await api.async_get_contract(PDL)

    assert contract.offpeak_hours == "HC (00H54-06H54;14H24-16H24)"
    assert api.offpeaks == [("00H54", "06H54"), ("14H24", "16H24")]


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


async def test_context_manager_closes_owned_session() -> None:
    """A session created by the library is closed on exit."""
    async with Enedis(CLIENT_ID, CLIENT_SECRET) as api:
        session = api.auth.session
        assert not session.closed
    assert session.closed


async def test_context_manager_keeps_given_session(session) -> None:
    """A session given by the caller is left open."""
    async with Enedis(CLIENT_ID, CLIENT_SECRET, session=session) as api:
        assert api.auth.session is session
    assert not session.closed
    # async_close still closes it explicitly.
    await api.async_close()
    assert session.closed


async def test_pdls_are_typed(api: Enedis) -> None:
    api.async_request = _routes(
        **{
            "/pdl": [
                {
                    "usage_point_id": PDL,
                    "name": "Maison",
                    "offpeak_hours": ["22:00-06:00"],
                    "selected_offer_id": "o1",
                    "has_production": False,
                },
                {"name": "no id: skipped"},
                "not a dict",
            ]
        }
    )
    pdls = await api.async_get_pdls()
    assert pdls == [
        Pdl(
            usage_point_id=PDL,
            name="Maison",
            offpeak_hours=["22:00-06:00"],
            selected_offer_id="o1",
            has_production=False,
        )
    ]
    assert pdls[0].is_active is True
    assert pdls[0].model_extra == {"has_production": False}


async def test_pdls_unexpected_payload(api: Enedis) -> None:
    api.async_request = _routes(**{"/pdl": {"detail": "nope"}})
    with pytest.raises(PayloadError):
        await api.async_get_pdls()


async def test_contact(api: Enedis) -> None:
    contact = {"customer_id": "1", "contact_data": {"email": "jean@example.org"}}
    mock = _routes(**{f"/enedis/contact/{PDL}": contact})
    api.async_request = mock
    assert await api.async_get_contact(PDL) == contact
    assert mock.await_args.kwargs["params"] == {"use_cache": "true"}


async def test_contact_2026_situations(api: Enedis) -> None:
    """A list of contract situations gives the consumption one."""
    situations = [
        {"contract_type": "Contrat GRD-A", "contact_data": {"phone": "1"}},
        {"contract_type": "Contrat GRD-F", "contact_data": {"phone": "2"}},
    ]
    api.async_request = _routes(**{f"/enedis/contact/{PDL}": situations})
    assert (await api.async_get_contact(PDL))["contact_data"] == {"phone": "2"}


async def test_contact_unexpected_payload(api: Enedis) -> None:
    api.async_request = _routes(**{f"/enedis/contact/{PDL}": "oops"})
    with pytest.raises(PayloadError):
        await api.async_get_contact(PDL)


@pytest.mark.parametrize(
    "service", [ServiceName.DAILY_CONSUMPTION, "daily_consumption", DAILY_CONSUM]
)
async def test_fetch_datas_accepts_service_name(api: Enedis, service) -> None:
    mock = _routes(**{f"/enedis/consumption/daily/{PDL}": {"meter_reading": {}}})
    api.async_request = mock
    await api.async_fetch_datas(service, PDL)
    assert mock.await_args.kwargs["path"] == f"/enedis/consumption/daily/{PDL}"


async def test_fetch_datas_valid_access_service_name(api: Enedis) -> None:
    api.async_request = _routes(**{"/pdl": [{"usage_point_id": PDL}]})
    assert (await api.async_fetch_datas(ServiceName.VALID_ACCESS, PDL))["valid"]


def test_service_name_covers_service_paths() -> None:
    assert {*SERVICE_PATHS, "valid_access"} == {member.value for member in ServiceName}


def test_contract_offpeak_intervals() -> None:
    contract = Contract(offpeak_hours="HC (01H30-08H00;12H30-14H00)")
    assert contract.offpeak_intervals == [("01H30", "08H00"), ("12H30", "14H00")]
    assert Contract().offpeak_intervals == []


async def test_offpeaks_per_pdl(api: Enedis, monkeypatch) -> None:
    """Each PDL is checked against the off-peak hours of its own contract."""
    monkeypatch.setattr(tz, "_override_timezone", ZoneInfo("Europe/Paris"))
    other = "99999999999999"
    mock = _routes(
        **{
            f"/enedis/contract/{PDL}": CONTRACT_2026,
            f"/enedis/contract/{other}": {**CONTRACT_2026, "comptage": None},
            "/pdl": [
                {"usage_point_id": PDL},
                {"usage_point_id": other, "offpeak_hours": ["12:30-14:00"]},
            ],
        }
    )
    api.async_request = mock
    paris = ZoneInfo("Europe/Paris")
    night = dt(2026, 12, 12, 23, 0, tzinfo=paris)
    noon = dt(2026, 12, 12, 13, 0, tzinfo=paris)

    assert await api.async_check_offpeak(PDL, night) is True
    assert await api.async_check_offpeak(other, night) is False
    assert await api.async_check_offpeak(other, noon) is True
    assert await api.async_check_offpeak(PDL, noon) is False
    assert await api.async_get_offpeaks(PDL) == [("22H00", "06H00")]
    assert await api.async_get_offpeaks(other) == [("12H30", "14H00")]
    # One contract call per PDL, then served from memory.
    contract_calls = [
        call
        for call in mock.await_args_list
        if call.kwargs["path"].startswith("/enedis/contract/")
    ]
    assert len(contract_calls) == 2
    # Backward compatible attribute: the last contract read.
    assert api.offpeaks == [("12H30", "14H00")]


DATA = {
    "meter_reading": {
        "usage_point_id": PDL,
        "interval_reading": [
            {"value": "1200", "date": "2026-12-10"},
            {"value": "1500", "date": "2026-12-11"},
        ],
    }
}


def test_data_collect_to_csv(tmp_path) -> None:
    data = DataCollect.model_validate(DATA)
    text = data.to_csv()
    assert text.splitlines() == ["date,value", "2026-12-10,1200", "2026-12-11,1500"]
    path = tmp_path / "data.csv"
    assert data.to_csv(path) is None
    assert path.read_text() == text


async def test_payload_errors_hide_personal_data(api: Enedis) -> None:
    """A malformed payload never puts the received values in the exception."""
    address = {"address": {"number_street_name": ["1 SECRET STREET"]}}
    api.async_request = _routes(
        **{
            f"/enedis/address/{PDL}": address,
            f"/enedis/contact/{PDL}": "1 SECRET STREET",
            "/pdl": {"name": "1 SECRET STREET"},
        }
    )
    for call in (
        api.async_get_address(PDL),
        api.async_get_contact(PDL),
        api.async_get_pdls(),
    ):
        with pytest.raises(PayloadError) as error:
            await call
        assert "SECRET" not in f"{error.value} {error.value.__cause__}"


@pytest.mark.parametrize("pdl", ["../../accounts/usage-stats?x=", "123#", "", "123\n"])
async def test_pdl_cannot_change_the_api_route(api: Enedis, pdl: str) -> None:
    """A PDL that is not made of digits is refused before any request."""
    api.async_request = AsyncMock()
    day = dt(2026, 12, 1)
    with pytest.raises(EnedisException):
        await api.async_get_address(pdl)
    with pytest.raises(EnedisException):
        await api.async_get_details_consumption(pdl, day, day)
    api.async_request.assert_not_awaited()
