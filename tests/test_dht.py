import logging
import pytest

from pytoniq.adnl.adnl import AdnlTransport
from pytoniq.adnl.dht import DhtClient, DhtNode
from pytoniq.adnl.overlay import OverlayTransport


adnl = AdnlTransport(timeout=5)


client = DhtClient.from_mainnet_config(adnl)


@pytest.mark.asyncio
async def test_dht():
    logging.basicConfig(level=logging.DEBUG)
    await adnl.start()

    overlay_id = OverlayTransport.get_mainnet_overlay_id(workchain=-1)
    resp = await client.find_value(key=client.get_dht_key_id_tl(overlay_id, name=b'nodes'))
    print(resp)

    assert resp['@type'] == 'dht.valueFound'
