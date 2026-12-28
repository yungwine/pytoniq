import asyncio
import pytest

from pytoniq.adnl.adnl import AdnlTransport
from pytoniq.adnl.dht import DhtClient


adnl = AdnlTransport(timeout=3)


async def connect_to_any(peers, connect):
    for peer in peers:
        try:
            await connect(peer)
            return peer
        except asyncio.TimeoutError:
            pass
    pytest.fail('not enough alive nodes in the config')


@pytest.mark.asyncio
async def test_connection():

    # start adnl receiving server
    await adnl.start()

    # take peers from public config
    peers = iter(DhtClient.from_mainnet_config(adnl).nodes_set)
    peer = await connect_to_any(peers, adnl.connect_to_peer)

    # ask peer for something
    await peer.get_signed_address_list()

    # send pings to peer
    await asyncio.sleep(2)

    await peer.disconnect()

    # add another peer, second way to connect to peer
    peer = await connect_to_any(peers, lambda p: p.connect())

    # 2 adnl channels
    print(adnl.channels)

    # check for pings
    await asyncio.sleep(10)

    # stop adnl receiving server
    await adnl.close()
