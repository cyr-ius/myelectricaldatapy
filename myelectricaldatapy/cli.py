"""Command line interface for the MyElectricalData v2 API.

Usage::

    export MED_CLIENT_ID=... MED_CLIENT_SECRET=...
    python -m myelectricaldatapy pdls
    python -m myelectricaldatapy daily 12345678901234 --start 2026-12-01

Every command prints its result as JSON on stdout. Exit codes: 0 on success,
1 on an API error (``EnedisException``), 2 on a usage error (bad arguments or
missing credentials).
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime as dt, time, timedelta
from enum import Enum
import json
import logging
import os
import sys
from typing import Any

from pydantic import BaseModel

from .api import Enedis
from .exceptions import EnedisException, ThrottlingError
from .tz import as_local, local_now

ENV_CLIENT_ID = "MED_CLIENT_ID"
ENV_CLIENT_SECRET = "MED_CLIENT_SECRET"

type Handler = Callable[[Enedis, argparse.Namespace], Awaitable[Any]]


def to_jsonable(value: Any) -> Any:
    """Convert an API result (pydantic models, dates, containers) to JSON data."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {_key(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, (dt, date, time)):
        return value.isoformat()
    if isinstance(value, Enum):
        return to_jsonable(value.value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _key(key: Any) -> str:
    """Return a JSON object key."""
    if isinstance(key, (dt, date, time)):
        return key.isoformat()
    if isinstance(key, Enum):
        return str(key.value)
    return str(key)


def parse_date(value: str) -> dt:
    """Parse ``YYYY-MM-DD`` (or a full ISO datetime) as a local datetime."""
    try:
        return as_local(dt.fromisoformat(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            f"invalid date {value!r}, expected YYYY-MM-DD"
        ) from error


def _today() -> dt:
    """Return local midnight of today."""
    return local_now().replace(hour=0, minute=0, second=0, microsecond=0)


def _range(args: argparse.Namespace, days: int) -> tuple[dt, dt]:
    """Return (start, end), defaulting to the last ``days`` days up to today."""
    end: dt = args.end or _today()
    start: dt = args.start or end - timedelta(days=days)
    return start, end


async def _pdls(api: Enedis, args: argparse.Namespace) -> Any:
    return await api.async_get_pdls()


async def _usage_stats(api: Enedis, args: argparse.Namespace) -> Any:
    return await api.async_get_usage_stats()


async def _contract(api: Enedis, args: argparse.Namespace) -> Any:
    return await api.async_get_contract(args.pdl)


async def _address(api: Enedis, args: argparse.Namespace) -> Any:
    return await api.async_get_address(args.pdl)


async def _daily(api: Enedis, args: argparse.Namespace) -> Any:
    start, end = _range(args, 7)
    if args.production:
        return await api.async_get_daily_production(args.pdl, start, end)
    return await api.async_get_daily_consumption(args.pdl, start, end)


async def _detail(api: Enedis, args: argparse.Namespace) -> Any:
    start, end = _range(args, 2)
    if args.production:
        return await api.async_get_details_production(args.pdl, start, end)
    return await api.async_get_details_consumption(args.pdl, start, end)


async def _max_power(api: Enedis, args: argparse.Namespace) -> Any:
    start, end = _range(args, 7)
    return await api.async_get_max_power(args.pdl, start, end)


async def _tempo(api: Enedis, args: argparse.Namespace) -> Any:
    return await api.async_get_tempo(args.start, args.end)


async def _tempo_days(api: Enedis, args: argparse.Namespace) -> Any:
    return await api.async_get_tempo_days()


async def _ecowatt(api: Enedis, args: argparse.Namespace) -> Any:
    return await api.async_get_ecowatt(args.start, args.end)


async def _offers(api: Enedis, args: argparse.Namespace) -> Any:
    return await api.async_get_offers(
        provider=args.provider,
        offer_type=args.type,
        power_kva=args.power_kva,
        name=args.name,
        include_history=args.history,
    )


async def _selected_offer(api: Enedis, args: argparse.Namespace) -> Any:
    return await api.async_get_selected_offer(args.pdl)


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    parser = argparse.ArgumentParser(
        prog="myelectricaldatapy",
        description="Query the MyElectricalData v2 API and print JSON.",
        epilog=(
            f"Credentials default to the {ENV_CLIENT_ID} and {ENV_CLIENT_SECRET} "
            "environment variables. Dates are YYYY-MM-DD, in local time; the end "
            "date is excluded."
        ),
    )
    parser.add_argument("--client-id", default=os.environ.get(ENV_CLIENT_ID))
    parser.add_argument(
        "--client-secret",
        default=os.environ.get(ENV_CLIENT_SECRET),
        help=f"visible in the process list and shell history: prefer {ENV_CLIENT_SECRET}",
    )
    parser.add_argument("--base-url", help="API base URL (default: production)")
    parser.add_argument(
        "--timeout", type=int, default=30, help="request timeout in seconds"
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=0,
        help="retries on throttling / transient errors (default: 0)",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="enable debug logging"
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, handler: Handler, help_: str) -> argparse.ArgumentParser:
        cmd = sub.add_parser(name, help=help_, description=help_)
        cmd.set_defaults(handler=handler)
        return cmd

    def add_range(cmd: argparse.ArgumentParser) -> None:
        cmd.add_argument("--start", type=parse_date, help="first day (YYYY-MM-DD)")
        cmd.add_argument("--end", type=parse_date, help="end day, excluded")

    add("pdls", _pdls, "list the delivery points of the account")
    add("usage-stats", _usage_stats, "show the API quotas of the account")
    add("contract", _contract, "show the contract of a PDL").add_argument("pdl")
    add("address", _address, "show the address of a PDL").add_argument("pdl")

    for name, handler, help_ in (
        ("daily", _daily, "daily energy (default: last 7 days)"),
        ("detail", _detail, "load curve (default: last 2 days)"),
    ):
        cmd = add(name, handler, help_)
        cmd.add_argument("pdl")
        add_range(cmd)
        cmd.add_argument(
            "--production",
            action="store_true",
            help="production instead of consumption",
        )

    cmd = add("max-power", _max_power, "daily max power (default: last 7 days)")
    cmd.add_argument("pdl")
    add_range(cmd)

    add_range(add("tempo", _tempo, "Tempo colours (default: today and tomorrow)"))
    add("tempo-days", _tempo_days, "Tempo days left in the season")
    add_range(add("ecowatt", _ecowatt, "Ecowatt signals (default: today, tomorrow)"))

    cmd = add("offers", _offers, "energy offers of the catalogue")
    cmd.add_argument("--provider", help="provider name or id")
    cmd.add_argument("--type", help="offer type: BASE, HC_HP, TEMPO...")
    cmd.add_argument("--power-kva", type=int, help="subscribed power in kVA")
    cmd.add_argument("--name", help="offer name, case ignored")
    cmd.add_argument("--history", action="store_true", help="include expired offers")

    add(
        "selected-offer", _selected_offer, "offer selected for a PDL on the account"
    ).add_argument("pdl")
    return parser


async def _run(args: argparse.Namespace) -> Any:
    """Create the client, run the command handler and close the client."""
    kwargs: dict[str, Any] = {"timeout": args.timeout}
    if args.base_url:
        kwargs["base_url"] = args.base_url
    if args.max_retries:
        kwargs["max_retries"] = args.max_retries
    api = Enedis(args.client_id, args.client_secret, **kwargs)
    try:
        handler: Handler = args.handler
        return await handler(api, args)
    finally:
        await api.async_close()


def main(argv: list[str] | None = None) -> int:
    """Run the command line interface and return the exit code."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else 2

    if not args.client_id or not args.client_secret:
        parser.print_usage(sys.stderr)
        print(
            "error: missing credentials, use --client-id/--client-secret or "
            f"the {ENV_CLIENT_ID}/{ENV_CLIENT_SECRET} environment variables",
            file=sys.stderr,
        )
        return 2

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        result = asyncio.run(_run(args))
    except ThrottlingError as error:
        retry = (
            f" (retry after {error.next_access_time})" if error.next_access_time else ""
        )
        print(f"error: {error}{retry}", file=sys.stderr)
        return 1
    except EnedisException as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    print(json.dumps(to_jsonable(result), indent=2, ensure_ascii=False))
    return 0
