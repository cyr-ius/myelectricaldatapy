"""Tests for the command line interface.

Missing credentials are a usage error: exit code 2 with a message on stderr.
"""

from __future__ import annotations

from collections.abc import Generator
from datetime import date, datetime as dt, timedelta
import json
import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import BaseModel
import pytest

from myelectricaldatapy.cli import main, to_jsonable
from myelectricaldatapy.exceptions import EnedisException, ThrottlingError
from myelectricaldatapy.tz import get_local_timezone, local_now


class _Model(BaseModel):
    """Stand-in for an API model."""

    usage_point_id: str
    day: date


@pytest.fixture(name="env")
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide credentials through the environment."""
    monkeypatch.setenv("MED_CLIENT_ID", "env-id")
    monkeypatch.setenv("MED_CLIENT_SECRET", "env-secret")


@pytest.fixture(name="api")
def api() -> Generator[MagicMock]:
    """Patch the Enedis client used by the CLI."""
    with patch("myelectricaldatapy.cli.Enedis") as cls:
        instance = cls.return_value
        instance.async_close = AsyncMock()
        yield cls


def _output(capsys: pytest.CaptureFixture[str]) -> object:
    return json.loads(capsys.readouterr().out)


def test_pdls_env_credentials(
    env: None, api: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Credentials come from the environment, models are dumped as JSON."""
    api.return_value.async_get_pdls = AsyncMock(
        return_value=[_Model(usage_point_id="123", day=date(2026, 12, 1))]
    )
    assert main(["pdls"]) == 0
    assert _output(capsys) == [{"usage_point_id": "123", "day": "2026-12-01"}]
    args, kwargs = api.call_args
    assert args == ("env-id", "env-secret")
    assert kwargs == {"timeout": 30}
    api.return_value.async_close.assert_awaited_once()


def test_options_override_env(
    env: None, api: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Command line options win over the environment, max_retries is passed."""
    api.return_value.async_get_usage_stats = AsyncMock(return_value={"limit": 5})
    code = main(
        [
            "--client-id",
            "id",
            "--client-secret",
            "secret",
            "--base-url",
            "http://localhost",
            "--timeout",
            "5",
            "--max-retries",
            "3",
            "usage-stats",
        ]
    )
    assert code == 0
    assert _output(capsys) == {"limit": 5}
    api.assert_called_once_with(
        "id", "secret", timeout=5, base_url="http://localhost", max_retries=3
    )


def test_missing_credentials(
    monkeypatch: pytest.MonkeyPatch, api: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Missing credentials are a usage error."""
    monkeypatch.delenv("MED_CLIENT_ID", raising=False)
    monkeypatch.delenv("MED_CLIENT_SECRET", raising=False)
    assert main(["pdls"]) == 2
    assert "missing credentials" in capsys.readouterr().err
    api.assert_not_called()


def test_daily_dates(
    env: None, api: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dates are parsed as local datetimes."""
    mock = AsyncMock(return_value={"2026-12-01": 1.5})
    api.return_value.async_get_daily_consumption = mock
    assert main(["daily", "123", "--start", "2026-12-01", "--end", "2026-12-03"]) == 0
    assert _output(capsys) == {"2026-12-01": 1.5}
    tz = get_local_timezone()
    mock.assert_awaited_once_with(
        "123", dt(2026, 12, 1, tzinfo=tz), dt(2026, 12, 3, tzinfo=tz)
    )


def test_daily_default_range(env: None, api: MagicMock) -> None:
    """Without dates, the last 7 days up to today are requested."""
    mock = AsyncMock(return_value=None)
    api.return_value.async_get_daily_consumption = mock
    assert main(["daily", "123"]) == 0
    _, start, end = mock.await_args.args
    assert end.date() == local_now().date()
    assert end - start == timedelta(days=7)
    assert end.tzinfo is not None


def test_production_routing(env: None, api: MagicMock) -> None:
    """--production calls the production endpoints."""
    instance = api.return_value
    instance.async_get_daily_production = AsyncMock(return_value=None)
    instance.async_get_daily_consumption = AsyncMock(return_value=None)
    instance.async_get_details_production = AsyncMock(return_value=None)
    instance.async_get_details_consumption = AsyncMock(return_value=None)

    assert main(["daily", "123", "--production"]) == 0
    instance.async_get_daily_production.assert_awaited_once()
    instance.async_get_daily_consumption.assert_not_awaited()

    assert main(["detail", "123", "--production"]) == 0
    instance.async_get_details_production.assert_awaited_once()
    _, start, end = instance.async_get_details_production.await_args.args
    assert end - start == timedelta(days=2)
    instance.async_get_details_consumption.assert_not_awaited()


def test_offers_options(env: None, api: MagicMock) -> None:
    """Offers filters are forwarded."""
    mock = AsyncMock(return_value=[])
    api.return_value.async_get_offers = mock
    argv = ["offers", "--provider", "EDF", "--type", "TEMPO", "--power-kva", "6"]
    assert main([*argv, "--history"]) == 0
    mock.assert_awaited_once_with(
        provider="EDF",
        offer_type="TEMPO",
        power_kva=6,
        name=None,
        include_history=True,
    )


def test_enedis_exception(
    env: None, api: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """API errors exit with 1 and are printed on stderr; the client is closed."""
    api.return_value.async_get_contract = AsyncMock(side_effect=EnedisException("boom"))
    assert main(["contract", "123"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error: boom" in captured.err
    api.return_value.async_close.assert_awaited_once()


def test_throttling_error(
    env: None, api: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Throttling errors show when to retry."""
    api.return_value.async_get_tempo = AsyncMock(
        side_effect=ThrottlingError("slow down", "2026-12-12T15:00:00Z")
    )
    assert main(["tempo"]) == 1
    assert "2026-12-12T15:00:00Z" in capsys.readouterr().err


def test_usage_errors(env: None, capsys: pytest.CaptureFixture[str]) -> None:
    """Bad arguments exit with 2."""
    assert main([]) == 2
    assert main(["daily", "123", "--start", "yesterday"]) == 2
    assert "invalid date" in capsys.readouterr().err


def test_to_jsonable() -> None:
    """Dates (also as keys), tuples and models are converted."""
    value = {date(2026, 1, 1): (_Model(usage_point_id="1", day=date(2026, 1, 2)),)}
    assert to_jsonable(value) == {
        "2026-01-01": [{"usage_point_id": "1", "day": "2026-01-02"}]
    }


def test_module_help() -> None:
    """python -m myelectricaldatapy --help works."""
    result = subprocess.run(
        [sys.executable, "-m", "myelectricaldatapy", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "usage-stats" in result.stdout
