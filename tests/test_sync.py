import time

import pytest
from pytoniq_core.tl.block import BlockIdExt

from pytoniq.liteclient import LiteClient
from pytoniq.liteclient.sync import blocks_to_bytes, store_blocks

INIT_BLOCK, KEY_BLOCK, LAST_BLOCK = [BlockIdExt(-1, None, i, bytes([i]) * 32, bytes([i]) * 32) for i in (1, 5, 9)]


@pytest.mark.asyncio
async def test_sync_to_stored_block(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    now = int(time.time())
    store_blocks(blocks_to_bytes(now + 1000, now, KEY_BLOCK, LAST_BLOCK), True, INIT_BLOCK.root_hash.hex())
    client = LiteClient('127.0.0.1', 0, 'LFnKVKTO+GYsOBrTH2xaVAGsOGEgSNGo0TRdDZmBeL4=', trust_level=0,
                        init_key_block=INIT_BLOCK)

    async def liteserver_request(method: str, data: dict):
        if method == 'getMasterchainInfo':
            return {'last': LAST_BLOCK.to_dict()}
        assert method == 'getBlockProof'
        assert data['known_block'] == KEY_BLOCK.to_dict()
        raise ConnectionError

    monkeypatch.setattr(client, 'liteserver_request', liteserver_request)
    with pytest.raises(ConnectionError):
        await client.get_trusted_last_mc_block()
    assert client.last_key_block == KEY_BLOCK
