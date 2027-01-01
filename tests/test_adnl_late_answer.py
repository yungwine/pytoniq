import asyncio

import pytest
import pytest_asyncio

from pytoniq.adnl.adnl import AdnlTransport

ADDR = ('127.0.0.1', 1)


@pytest_asyncio.fixture
async def transport(monkeypatch):
    transport = AdnlTransport(timeout=1, local_address=('127.0.0.1', None))
    monkeypatch.setattr(transport, '_decrypt_any', lambda packet: (packet, None))
    await transport.start()
    yield transport
    transport.listener.cancel()
    transport.transport.abort()


def receive(transport: AdnlTransport, message: dict):
    data = transport.compute_flags_for_packet({'rand1': b'\x01' * 7, 'rand2': b'\x02' * 7, 'message': message})
    transport.protocol.datagram_received(transport.schemas.serialize(transport.adnl_packet_content_sch, data), ADDR)


def answer(transport: AdnlTransport, query_id: bytes) -> dict:
    pong = transport.schemas.serialize(transport.schemas.get_by_name('dht.pong'), {'random_id': 1})
    return {'@type': 'adnl.message.answer', 'query_id': query_id, 'answer': pong}


def send_query(transport: AdnlTransport, query_id: bytes) -> asyncio.Future:
    return transport._process_outcoming_message({'@type': 'adnl.message.query', 'query_id': query_id})


async def check_listener(transport: AdnlTransport):
    query_id = b'\xff' * 32
    future = send_query(transport, query_id)
    receive(transport, answer(transport, query_id))
    assert (await asyncio.wait_for(future, 1))['random_id'] == 1


@pytest.mark.asyncio
async def test_repeated_answer(transport):
    query_id = b'\x11' * 32
    future = send_query(transport, query_id)
    receive(transport, answer(transport, query_id))
    receive(transport, answer(transport, query_id))
    assert (await asyncio.wait_for(future, 1))['random_id'] == 1
    await check_listener(transport)


@pytest.mark.asyncio
async def test_answer_after_timeout(transport):
    query_id = b'\x22' * 32
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(send_query(transport, query_id), 0.01)
    receive(transport, answer(transport, query_id))
    await check_listener(transport)


@pytest.mark.asyncio
async def test_confirm_channel_after_timeout(transport):
    key = '33' * 32
    future = transport._process_outcoming_message({'@type': 'adnl.message.createChannel', 'key': key})
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(future, 0.01)
    receive(transport, {'@type': 'adnl.message.confirmChannel', 'key': '44' * 32, 'peer_key': key, 'date': 0})
    await check_listener(transport)
