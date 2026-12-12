#!/usr/bin/env python3
"""Example code."""

import asyncio
from datetime import timedelta
import logging

import yaml

from myelectricaldatapy import Enedis, EnedisByPDL, EnedisException
from myelectricaldatapy.tz import local_now

logger = logging.getLogger()
logger.setLevel(logging.INFO)
# create console handler and set level to debug
ch = logging.StreamHandler()
formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
ch.setFormatter(formatter)
logger.addHandler(ch)

# Fill out the secrets in secrets.yaml, you can find an example
# _secrets.yaml file, which has to be renamed after filling out the secrets.
with open("./secrets.yaml", encoding="UTF-8") as file:
    secrets = yaml.safe_load(file)

CLIENT_ID = secrets["CLIENT_ID"]
CLIENT_SECRET = secrets["CLIENT_SECRET"]
PDL = secrets["PDL"]


async def async_main() -> None:
    """Main function."""

    api = Enedis(client_id=CLIENT_ID, client_secret=CLIENT_SECRET)

    try:
        logger.info(await api.async_get_pdls())
        start = local_now() - timedelta(days=7)
        end = local_now()
        data = await api.async_fetch_datas("consumption_load_curve", PDL, start, end)
        logger.info(data)
        data = await api.async_get_contract(PDL)
        logger.info(data)
        data = await api.async_get_addresses(PDL)
        logger.info(data)
    except EnedisException as error:
        logger.error(error)

    await api.async_close()

    myPdl = EnedisByPDL(PDL, CLIENT_ID, CLIENT_SECRET)
    try:
        await myPdl.async_update()
        logger.info(myPdl.stats)
    except EnedisException as error:
        logger.error(error)

    await myPdl.async_close()


if __name__ == "__main__":
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    asyncio.run(async_main())
