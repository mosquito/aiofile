import asyncio
from functools import partial

import pytest
from caio import variants_asyncio

from aiofile import AIOFile, async_open


@pytest.fixture(
    params=[None, *variants_asyncio],
    ids=lambda module: module.__name__ if module else "default",
)
async def aio_context(request):
    if request.param is None:
        yield None
        return

    async with request.param.AsyncioContext(
        loop=asyncio.get_event_loop()
    ) as context:
        yield context


@pytest.fixture
def aio_file_maker(aio_context):
    return partial(AIOFile, context=aio_context)


@pytest.fixture(name="async_open")
def async_open_maker(aio_context):
    return partial(async_open, context=aio_context)
