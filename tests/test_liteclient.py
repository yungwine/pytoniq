import asyncio
import time

import pytest
import random

import pytest_asyncio
from pytoniq_core import begin_cell

from pytoniq import LiteClient


async def connect_to_any(from_config, trust_level: int) -> LiteClient:
    for i in range(8):
        client = from_config(ls_i=i, trust_level=trust_level)
        try:
            await client.connect()
            return client
        except asyncio.TimeoutError:
            await client.close()
    pytest.fail('no alive liteservers in the config')


@pytest_asyncio.fixture
async def client():
    while True:
        client = LiteClient.from_testnet_config(random.randint(0, 7), trust_level=1)
        try:
            await client.connect()
            yield client
            await client.close()
            return
        except:
            continue


@pytest_asyncio.fixture
async def mainnet_client():
    client = await connect_to_any(LiteClient.from_mainnet_config, trust_level=1)
    yield client
    await client.close()


@pytest.mark.asyncio
async def test_init():
    # client = LiteClient.from_mainnet_config(ls_i=0, trust_level=2)
    # await client.connect()
    # await client.reconnect()
    # await client.close()

    client = await connect_to_any(LiteClient.from_testnet_config, trust_level=2)
    await client.reconnect()
    await client.close()

    # try:
    #     client = LiteClient.from_mainnet_config(random.randint(0, 8), trust_level=0)
    #     await client.connect()
    #     await client.close()
    # except asyncio.TimeoutError:
    #     print('skipping')


@pytest.mark.asyncio
async def test_methods(client: LiteClient, mainnet_client: LiteClient):
    await client.get_masterchain_info()
    await client.get_config_all()
    await client.raw_get_block(client.last_mc_block)
    lib = 'c245262b8c2bce5e9fcd23ca334e1d55fa96d4ce69aa2817ded717cefcba3f73'
    fake_lib = '0000000000000000000000000000000000000000000000000000000000000000'
    res = await mainnet_client.get_libraries([lib, lib, fake_lib, lib])
    assert len(res) == 2
    assert res[lib].hash.hex() == lib
    assert res[fake_lib] is None


@pytest.mark.asyncio
async def test_get_method(client: LiteClient):

    result = await client.run_get_method(address='EQBvW8Z5huBkMJYdnfAEM5JqTNkuWX3diqYENkWsIL0XggGG', method='seqno',
                                         stack=[])
    assert isinstance(result[0], int)
    result2 = await client.run_get_method_local(address='EQBvW8Z5huBkMJYdnfAEM5JqTNkuWX3diqYENkWsIL0XggGG', method='seqno',
                                                stack=[])
    assert result2 == result


@pytest.mark.asyncio
@pytest.mark.parametrize('trust_level', [1, 2])
async def test_get_libraries_duplicates(trust_level: int, monkeypatch):
    client = LiteClient('127.0.0.1', 0, 'LFnKVKTO+GYsOBrTH2xaVAGsOGEgSNGo0TRdDZmBeL4=', trust_level=trust_level)
    lib_cell = begin_cell().store_uint(1, 32).end_cell()
    lib = lib_cell.hash.hex()
    fake_lib = '00' * 32

    async def liteserver_request(method: str, data: dict):
        assert method == 'getLibraries'
        return {'result': [{'hash': lib, 'data': lib_cell.to_boc()}]}

    monkeypatch.setattr(client, 'liteserver_request', liteserver_request)

    res = await client.get_libraries([lib, fake_lib, lib, fake_lib, bytes(32)])
    assert len(res) == 2
    assert res[lib].hash == lib_cell.hash
    assert res[fake_lib] is None
