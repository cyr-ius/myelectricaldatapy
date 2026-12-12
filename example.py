#!/usr/bin/env python3
"""Example code.

For quick queries without writing code, see the command line interface:
``MED_CLIENT_ID=... MED_CLIENT_SECRET=... python -m myelectricaldatapy --help``.
"""

import asyncio
from datetime import timedelta
import logging

import yaml

from myelectricaldatapy import Enedis, EnedisByPDL, EnedisException
from myelectricaldatapy.tz import local_now

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Fill out the secrets in secrets.yaml (see _secrets.yaml for an example).
with open("./secrets.yaml", encoding="UTF-8") as file:
    secrets = yaml.safe_load(file)

CLIENT_ID = secrets["CLIENT_ID"]
CLIENT_SECRET = secrets["CLIENT_SECRET"]
PDL = secrets["PDL"]


async def async_main() -> None:
    """Main function."""
    end = local_now()
    start = end - timedelta(days=7)

    # Low-level client: one method per API endpoint, pydantic models returned.
    async with Enedis(CLIENT_ID, CLIENT_SECRET) as api:
        try:
            logger.info(await api.async_get_pdls())
            logger.info(await api.async_get_contract(PDL))
            logger.info(await api.async_get_address(PDL))
            logger.info(await api.async_get_daily_consumption(PDL, start, end))
        except EnedisException as error:
            logger.error(error)

    # High-level helper for one delivery point (statistics need pandas:
    # pip install "myelectricaldatapy[analytics]").
    async with EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET) as my_pdl:
        try:
            await my_pdl.async_update()
            logger.info(my_pdl.stats)
        except EnedisException as error:
            logger.error(error)


if __name__ == "__main__":
    asyncio.run(async_main())
